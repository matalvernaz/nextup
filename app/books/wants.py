"""Requesting a book, and reporting what has become of the request.

One code path, used by both the HTML form and the JSON API. Everything that
guards an acquisition -- the daily allowance, the duplicate check, the ledger
entry, the immediate search -- lives here, so a second caller cannot be added
later that quietly skips half of it.
"""
import re
import time

from .. import artwork, config, held, jellyfin, listenarr, logs, notices
from .. import store as ledger
from . import engine, store

log = logs.get("wants")

#: A request whose book has not arrived and has not been waiting long.
ON_ITS_WAY = "on_its_way"
#: Waiting long enough that calling it an arrival would be a lie. Not a
#: failure: the book stays monitored and Listenarr's sweep keeps retrying.
STILL_LOOKING = "still_looking"
#: The book is in Jellyfin. The row becomes an ordinary library item.
IN_LIBRARY = "in_library"

DAY_SECONDS = 24 * 3600


class Denied(Exception):
    """The request was refused before anything was acquired."""


class AllowanceExhausted(Denied):
    """Refused because the day's allowance is spent, and for no other reason.

    Its own type so a caller asking for several books can tell the cap from
    Listenarr declining one of them: the first ends the batch, the second
    does not.
    """


def daily_cap(user: jellyfin.User) -> int | None:
    """Books this account may ask for in a day, or None when it is not capped.

    Its own number where a keyholder has set one. This path keeps its own
    allowance arithmetic, so it has to ask the same question the shared one
    asks -- reading `BOOK_DAILY_CAP` here while `capabilities` published an
    override meant a listener was told six and refused at the fourth.
    """
    if user.is_admin:
        return None
    return store.daily_cap(user.key, config.BOOK_DAILY_CAP)


def allowance(user: jellyfin.User) -> int | None:
    """Requests this account has left today, or None when it is not capped."""
    cap = daily_cap(user)
    if cap is None:
        return None
    used = store.requests_since(user.key, time.time() - DAY_SECONDS)
    return max(0, cap - used)


def want(
    user: jellyfin.User,
    asin: str,
    title: str = "",
    recommendation_id: str | None = None,
    metadata: dict | None = None,
    over_limit: bool = False,
    approved: bool = False,
    detail: str = "",
    *,
    direct_book: bool = False,
) -> tuple[str, str]:
    """Ask for one book. Returns (state, message). Raises Denied if refused.

    `over_limit` and `approved` mean what they do on the shared path: past the
    allowance the ask waits for a keyholder instead of being refused, and a
    keyholder's yes is asked again on the asker's behalf, free.

    Ordered so that nothing is charged against the allowance until Listenarr
    has actually accepted the book, and so that a repeated tap is free: the
    ledger entry is keyed on (account, ASIN), and a second one neither restarts
    the clock nor spends another request.

    `metadata` is the add-shaped record when the caller already has it; a
    series listing does, and passing it spares Listenarr a lookup per book.

    `detail` is how a keyholder's notice describes a book held past the limit,
    when "a book" would mislead: one asked for because it came out in a series
    the person follows was not tapped by them today.

    `direct_book` applies to this submission only. A hold, approval replay
    or another account riding along cannot inherit it.
    """
    # Same reason as the shared path: the duplicate check, the allowance check,
    # the Listenarr add and the ledger write are four steps with three
    # decisions between them, and two taps arriving together both used to find
    # the day's allowance unspent.
    # And the household lock for this book, taken second and always in this
    # order. It makes admitting a book and calling it off mutually exclusive
    # across accounts: cancel counts the remaining waiters and then tells
    # Listenarr to stop, and a request admitted between those two steps used to
    # be stopped by somebody else's cancellation while keeping its ledger row
    # and its spent allowance. Cancel takes only the household lock, so there is
    # no opposite ordering and no cycle.
    with store.key_lock(user.key, store.MEDIUM):
        with store.key_lock("item", store.MEDIUM, asin):
            return _admit(user, asin, title, recommendation_id, metadata,
                          over_limit, approved, detail, direct_book=direct_book)


def _admit(user, asin, title, recommendation_id, metadata,
           over_limit=False, approved=False, detail="", *, direct_book=False):
    """The guarded half of `want`. Never called without its lock held."""
    already = _request_row(user.key, asin)
    if already is not None:
        if already["fulfilled_at"] is None:
            state = _state(already)
            if approved:
                # Already on its way for them, so there is nothing to approve.
                ledger.drop_held(user.key, store.MEDIUM, asin)
            log.info("want repeat user=%s asin=%s state=%s "
                     "(no allowance spent)", user.key, asin, state)
            return state, "Already on its way"
        # A book that arrived once may be asked for again, and this path has
        # always let one through to Listenarr. The closed row has to go with
        # it: `record_request` will not write over a row that is already
        # there, so the second ask reached Listenarr, was charged for, and
        # left nothing on the list to say any of that had happened.
        store.forget_request(user.key, asin)
        log.info("want reopened user=%s asin=%s: a book that arrived once is "
                 "being asked for again", user.key, asin)

    # Recheck library ownership at admission, including requests made without
    # a preceding search (imports and older native clients).
    from . import shelves
    asins, _ = shelves.owned_index(user)
    if asin.upper() in {value.upper() for value in asins}:
        held.settle_owned(store.MEDIUM, asin)
        return IN_LIBRARY, "Already in the library."

    cost, pool = 1, ""
    remaining = None if approved else allowance(user)
    if approved:
        # A keyholder's yes: past the allowance by definition, and free.
        cost, pool = 0, ledger.APPROVED_POOL
    elif remaining is not None and remaining <= 0:
        cap = daily_cap(user)
        if not (over_limit and held.enabled()):
            log.warning("want denied user=%s asin=%s reason=daily-cap cap=%d",
                        user.key, asin, cap)
            raise AllowanceExhausted(
                "This account cannot ask for books. A keyholder can give it "
                "an allowance." if cap <= 0 else
                f"That is {cap} books today. "
                "The allowance frees up again as the day rolls on.")
        waiting = ledger.held(user.key, store.MEDIUM, asin)
        if waiting is not None and waiting["state"] == ledger.HELD_WAITING:
            # Within the allowance a waiting ask simply goes through, so this
            # is only a repeat while the allowance is still short.
            log.info("want repeat user=%s asin=%s state=held "
                     "(no allowance spent)", user.key, asin)
            return held.WAITING_FOR_APPROVAL, held.repeat_message(
                held.goes_through_by_itself(cap))
        if not ledger.waiting(store.MEDIUM, asin):
            hit = {"title": title}
            if metadata is not None:
                hit["metadata"] = metadata
            return held.hold(user, store.MEDIUM, asin, store.UNIT, hit, "",
                             "Books", cap, detail or "a book")
        # Already on order for somebody else in the household, so it costs
        # nothing more and there is nothing for a keyholder to decide.
        cost = 0

    log.info("want user=%s asin=%s title=%r remaining=%s",
             user.key, asin, title, "uncapped" if remaining is None else remaining)
    # Only named when there is one: the existing callers and their test
    # doubles know `add` by its two-argument shape.
    result = (listenarr.add(asin, metadata=metadata) if metadata is not None
              else listenarr.add(asin))
    if not result.ok:
        log.warning("want refused user=%s asin=%s reason=%s", user.key, asin, result.message)
        raise Denied(result.message)

    # What Listenarr resolved the ASIN to, preferred over what the caller typed:
    # it is the spelling the tagger will use when the book lands, and the
    # arrival check has to recognise it.
    recorded_title = result.title or title
    store.record_request(user.key, asin, recorded_title, result.authors,
                         cost=cost, allowance=pool, direct_book=direct_book and not approved)
    # Their own held ask, if any, is answered now: the approved one, or one
    # declined earlier and asked for again within the allowance.
    ledger.drop_held(user.key, store.MEDIUM, asin)
    held.ride_along(store.MEDIUM, asin, lambda row: store.record_request(
        row["user_key"], asin, recorded_title, result.authors, cost=0,
        allowance=ledger.APPROVED_POOL), except_user_key=user.key,
        tell=not approved)
    store.record_feedback(user.key, asin, "want", recommendation_id)
    log.info("want accepted user=%s asin=%s audiobook_id=%s listenarr=%r",
             user.key, asin, result.audiobook_id, result.message)

    if result.audiobook_id is None:
        # Nothing to hand the queue, so the book waits for the 6-hourly sweep.
        log.warning("want asin=%s has no Listenarr id; immediate search skipped, "
                    "the sweep will pick it up", asin)
    elif listenarr.enqueue_search(result.audiobook_id):
        log.info("search queued asin=%s audiobook_id=%s", asin, result.audiobook_id)
    else:
        log.warning("search queue refused asin=%s audiobook_id=%s; "
                    "the book stays monitored for the 6-hourly sweep",
                    asin, result.audiobook_id)
    return ON_ITS_WAY, result.message


def cancel(user: jellyfin.User, asin: str) -> tuple[bool, str]:
    """Take one book off this account's list and call its acquisition off.

    Returns (removed, message). Removing does NOT dismiss: a book abandoned
    because it has been three days coming is not a book somebody has stopped
    wanting, and the shelf is free to offer it again once Listenarr no longer
    holds it.

    Two things make this more than a delete:

    * **Listenarr's row belongs to the household, not to one account.** A book
      two people asked for is one acquisition, so it is only called off when
      nobody else is still waiting on it. Files and folder are left alone
      either way -- this cancels a search, it does not delete a book.
    * **The ledger row goes even when Listenarr will not answer.** The row is
      the thing on screen that was asked to go, and refusing would leave it
      there for as long as Listenarr stayed down, with no way to clear it. The
      message says which of the two happened rather than claiming both.
    """
    # Dropped and counted in one transaction, so two accounts cancelling the
    # same book at the same moment cannot each read the other as still waiting
    # and leave Listenarr searching for something nobody is on the list for.
    # Held across the count and the stop. release_request is atomic in itself,
    # but the Listenarr delete ran after its transaction closed, and a request
    # admitted in that gap was called off by this cancellation while its ledger
    # row and its spent allowance survived.
    if (withdrawn := held.withdraw(user, store.MEDIUM, asin)) is not None:
        return withdrawn
    with store.key_lock("item", store.MEDIUM, asin):
        existed, others = store.release_request(user.key, asin)
        if not existed:
            log.info("cancel user=%s asin=%s no-such-request", user.key, asin)
            return False, "That book is not on your list."

        if others:
            store.record_feedback(user.key, asin, "cancel")
            log.info("cancel user=%s asin=%s kept in Listenarr for %s",
                     user.key, asin, sorted(others))
            return True, ("Taken off your list. Somebody else is waiting on it, "
                          "so it is still being looked for.")

        called_off = _stop_acquiring(asin)
    store.record_feedback(user.key, asin, "cancel")
    log.info("cancel user=%s asin=%s listenarr_deleted=%s",
             user.key, asin, called_off)
    if called_off:
        return True, "Taken off your list, and the search was called off."
    return True, ("Taken off your list. Listenarr could not be told to stop, "
                  "so the book may still turn up.")


def _stop_acquiring(asin: str) -> bool:
    """Drop Listenarr's row for one book, keeping anything already on disk."""
    row = listenarr.find_by_asin(asin)
    if row is None:
        # Nothing to call off: the sweep never got a row for it, or somebody
        # has already removed one. Either way the acquisition is not running.
        return True
    audiobook_id = listenarr._audiobook_id(row)
    if audiobook_id is None:
        log.warning("cancel asin=%s: Listenarr row carries no id, cannot delete", asin)
        return False
    return listenarr.delete(audiobook_id)


def dismiss(
    user: jellyfin.User, asin: str, recommendation_id: str | None = None
) -> None:
    """Hide this book from this account for the configured cooling-off period."""
    log.info("dismiss user=%s asin=%s", user.key, asin)
    store.dismiss(user.key, asin)
    store.record_feedback(user.key, asin, "dismiss", recommendation_id)


def restore(
    user: jellyfin.User, asin: str, recommendation_id: str | None = None
) -> bool:
    """Undo a dismissal and make the book eligible again."""
    restored = store.undismiss(user.key, asin)
    if restored:
        store.record_feedback(user.key, asin, "restore", recommendation_id)
    log.info("restore user=%s asin=%s restored=%s", user.key, asin, restored)
    return restored


def states(user_key: str, owned: tuple[set, dict] | None) -> list[dict]:
    """This account's requests, each with its current state.

    `owned` is the library index -- ASINs, and normalised titles to author sets
    -- which the engine builds on every run anyway. Only Jellyfin settles an
    arrival. The response boundaries may add optional acquisition explanations;
    this shared read never fetches them for search or background sweeps.

    `None` means the index could not be had. The rows are still reported, with
    the state their age implies, and nothing is settled: a book that has
    arrived reads as still coming until the next read. That is the same
    staleness this index already carries between rebuilds, and much better
    than the alternative -- the whole request list, films and series and music
    included, disappearing behind a 503 because one library listing timed out.
    """
    rows = store.requests_for(user_key)
    arrived: set[str] = set()
    if owned is not None:
        asins, by_title = owned
        arrived = {r["asin"] for r in rows
                   if r["fulfilled_at"] is None and _arrived(r, asins, by_title)}
        if arrived:
            log.info("requests fulfilled user=%s asins=%s",
                     user_key, sorted(arrived))
            _stop_looking(arrived)
            # The edition's own year and ASIN, onto the item that fulfilled
            # it, behind this read. Imported here: stamp imports this module.
            from . import stamp
            stamp.soon([r for r in rows if r["asin"] in arrived])
        # Told once, here, where an arrival is settled, and only what this read
        # closed: another reader may have settled it side by side. Not an
        # imported row.
        closed = store.fulfil_requests(user_key, arrived)
        notices.arrived(user_key, "book", [
            (r["asin"], r["title"]) for r in rows
            if r["asin"] in closed and r.get("allowance") != ledger.IMPORT_POOL])
    else:
        log.warning("reporting %d book request(s) unsettled user=%s: the "
                    "library index could not be read", len(rows), user_key)

    out = []
    for row in rows:
        if row["asin"] in arrived:
            row = {**row, "fulfilled_at": time.time()}
        out.append({
            "asin": row["asin"],
            "title": row["title"] or "",
            "requested_at": row["requested_at"],
            "state": _state(row),
            **_cover(row["asin"]),
        })
    return out


def _cover(asin: str) -> dict:
    """A requested book's cover, from the product lookup asking already cached.

    Read from the cache and never fetched: asking for a book looks its product
    up to hand it to Listenarr, so the picture is usually already here, and a
    list of requests must not cost an Audible request per row to draw.
    """
    return artwork.art(artwork.audible_cover(store.get_product(asin)))


def _stop_looking(asins: set[str]) -> None:
    """Take books that have just arrived out of Listenarr's search sweep.

    Listenarr adds monitored, and monitored is what its six-hourly automatic
    search selects on -- so a book went on being searched for after it was in
    the library, for as long as the quality evaluator could not prove the copy
    met the profile's cutoff. Measured on the live server 2026-09-12: of 184
    monitored books, 162 already had their files, and one cycle put 757 queries
    through MyAnonaMouse on their behalf. This service asked for those books,
    so it is the thing that should say when it has stopped asking.

    Best effort, and never raised: the book has arrived either way, and a
    request list that failed because a cleanup step could not reach Listenarr
    would be reporting the wrong thing entirely. A failure is logged with what
    it costs, because the cost is silent otherwise.
    """
    for asin in sorted(asins):
        # Broad on purpose. `unmonitor` handles the HTTP errors it expects, but
        # the lookup in front of it is a second call and this runs inside the
        # request list: anything that escapes here would blank a page that had
        # already worked out the right answer.
        try:
            stopped = listenarr.unmonitor_by_asin(asin)
        except Exception:
            log.warning("unmonitor raised for %s", asin, exc_info=True)
            stopped = False
        if not stopped:
            log.warning(
                "could not stop Listenarr looking for %s; it stays in the "
                "six-hourly sweep until it is unmonitored by hand", asin)


def _arrived(row: dict, asins: set, by_title: dict) -> bool:
    """Whether the book behind one request is now in the library.

    NOT an ASIN test, though it was one until 2026-08-28 and every request made
    through the app was stuck at "on its way" because of it. The ASIN asked for
    belongs to whichever marketplace the book was found in, and the tagger
    writes the one the other store issued for the same edition: "Splinter Angel:
    Book 1" was asked for as B0FMS8SNXH and sits in the library as B0FMS7YS1C.
    The two never meet, so the request could never be fulfilled.

    Close to `engine._already_owned` and deliberately not that call. That one
    asks "is this suggestion already on the shelf" of forty candidates against
    the whole library, where a bare title match over-suppresses and an author
    must agree. Here the title is the one that was asked for by name, so a title
    match is the evidence and an author is a guard on it -- applied when both
    sides carry one, which a row written before authors were kept does not.
    """
    if row["asin"] in asins:
        return True
    wanted = {engine._norm_author(a) for a in row.get("authors") or []}
    title = row.get("title") or ""
    for key in _requested_title_keys(title):
        # A prefix shared with other books is not the book: "Disney Princess"
        # heads five of them here, and a request for a sixth read as arrived,
        # which also tells Listenarr to stop looking for it (2026-09-24).
        if key not in by_title or engine.shares_only_a_prefix(key, title, by_title):
            continue
        owners = by_title[key]
        if not owners or not wanted or (wanted & owners):
            return True
    return False


_TRAILING_PARENTHETICAL = re.compile(r"\s*\([^()]*\)\s*$")
# A tail that is only a volume label is not a title: "Splinter Angel: Book 1"
# must not be found under "book 1".
_VOLUME_ONLY = re.compile(r"^(book|bk|vol|volume|part|no|number)\s+\S+$")


def _requested_title_keys(title: str) -> set[str]:
    """Forms a requested title may take on the shelf.

    Wider than `engine._title_keys`, on purpose. That one keeps the head of a
    colon split and nothing else, which is right for the owned check it serves
    -- a suggestion tested against three thousand titles must not over-match --
    and too narrow here, where the title was asked for by name and an author
    still has to agree. Two live shapes it could not see, both stuck at "still
    looking" on 2026-09-04 with the book already playing from the library:

    - a trailing qualifier in parentheses: "The House of Hades (Heroes of
      Olympus Book 4)" is filed as "The House of Hades";
    - a series before the colon: "The Heroes of Olympus: The Demigod Diaries"
      is filed as "The Demigod Diaries".
    """
    keys = set(engine._title_keys(title))
    bare = _TRAILING_PARENTHETICAL.sub("", title).strip()
    if bare and bare != title:
        keys |= engine._title_keys(bare)
    for text in {title, bare}:
        for sep in (":", " - ", " \u2014 "):
            if sep not in text:
                continue
            tail = engine._norm(text.split(sep, 1)[1])
            # Two words minimum, as `_title_keys` asks of a head, or short
            # titles collide across unrelated books.
            if tail and len(tail.split()) >= 2 and not _VOLUME_ONLY.match(tail):
                keys.add(tail)
    return keys


def _request_row(user_key: str, asin: str) -> dict | None:
    return store.request_row(user_key, asin)


def _state(row: dict) -> str:
    if row["fulfilled_at"] is not None:
        return IN_LIBRARY
    waited = time.time() - row["requested_at"]
    if waited > config.BOOK_STILL_LOOKING_AFTER_HOURS * 3600:
        return STILL_LOOKING
    return ON_ITS_WAY
