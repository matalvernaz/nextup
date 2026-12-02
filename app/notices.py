"""Telling somebody, on their phone, what happened to something they asked for.

An ask past the daily limit waits for a keyholder, and until now the only way
to learn what became of it was to open the request list and look. Now a
keyholder's yes or no, an ask going through by itself once the allowance had
room, somebody else's ask settling one that waited, a new book asked for from a
followed series, what they asked for reaching the library, the download of it
failing, being refused by the library or standing still, and the audio
description they asked for being ready are each said to the person, on the
phones where they use EchoFin.

Jellyfin delivers: Matt's fork keeps the phones each account signed in on,
and the key Apple wants, for its new-episode notifications already
(`jellyfin.notify_user`). This decides who is told what. Nobody is told
anything until they turn it on (`PUT /request-notices`), and a server whose
Jellyfin cannot deliver says so in its capabilities and is never asked.

Every notice is sent beside whatever caused it, on a thread of its own, so a
slow or absent Jellyfin costs the request nothing.
"""
import threading
import time

import httpx

from . import (config, describarr, jellyfin, listenarr, logs, phases,
               queue_details, store)
from .books import acquisition

log = logs.get("notices")

#: The per-account choice, in `user_settings`: "on", or absent for off.
SETTING = "REQUEST_NOTICES"
#: What kind of notice this is, for the phone to know what a tap opens.
KIND = "requests"
#: How long a Jellyfin that said it cannot send is left alone.
UNAVAILABLE_RETRY_SECONDS = 3600
#: More arrivals at once than this are said in one notice rather than one each.
MOST_ARRIVALS_NAMED = 3
#: How long after starting the first look for arrivals runs.
ARRIVALS_FIRST_DELAY_SECONDS = 180
#: The kind of notice that says a description somebody asked for is ready. Not
#: KIND: the phone opens the request list for that one, and a description is
#: not on it.
DESCRIBED_KIND = "described"
#: How long a title somebody asked to have described is watched for. One not
#: done by then is forgotten rather than asked about for ever.
DESCRIPTION_WAIT_DAYS = 30
#: What describarr says of a file whose description is there.
DESCRIPTION_READY = ("described", "already_described")
#: What it says once it has given up on one: no source had it, the one found
#: was refused, or the work failed. Anything else is still to come.
DESCRIPTION_GAVE_UP = ("no_match", "rejected", "error")

#: What a trouble's notice is headed, by phase (`phases.TROUBLE`).
TROUBLE_HEADINGS = {
    phases.FAILED: "Download failed",
    phases.IMPORT_BLOCKED: "Download needs a look",
    phases.STALLED: "Download stuck",
}
#: While a library keeps changing, how often it is looked at anyway. A season,
#: or a night's imports, lands as a change a minute for as long as it takes;
#: this looks every few minutes while it goes on, and once more when it stops.
TRIGGER_BUSY_SECONDS = 300

_unavailable_until = 0.0
_guard = threading.Lock()
#: Held by every look at arrivals, so the regular pass and a quick one never
#: settle the same arrival side by side and tell it twice.
_pass_lock = threading.Lock()
#: The library counts the quick look last saw, and since when each medium has
#: been changing without a look (`_trigger_tick`).
_trigger_counts: dict[str, int] | None = None
_trigger_pending: dict[str, float] = {}

#: What a state means, said after what happened.
_STATE_SENTENCES = {
    "on_its_way": "It is on its way.",
    "still_looking": "It is being looked for.",
    "in_library": "It is already in the library.",
}


def supported() -> bool:
    """Whether this server's Jellyfin can put a notice on a phone at all."""
    return config.REQUEST_NOTICES


def wanted(user_key: str) -> bool:
    """Whether this account asked to be told."""
    return store.user_setting(user_key, SETTING) == "on"


def set_wanted(user_key: str, on: bool) -> None:
    store.put_user_setting(user_key, SETTING, "on" if on else "")


def capability(user: jellyfin.User) -> dict:
    """The `requestNotices` block: whether this server can, and whether they want it."""
    return {"supported": supported(), "on": supported() and wanted(user.key)}


def tell(user_key: str, title: str, body: str, medium: str,
         item_key: str) -> threading.Thread | None:
    """Put one notice on this account's phones, if they asked for them.

    Returns the thread sending it, so a test can wait for it, or None when
    nothing is sent.
    """
    return _deliver(user_key, KIND, title, body, _opens(medium, item_key))


def _tell_now(user_key: str, title: str, body: str, medium: str,
              item_key: str) -> bool:
    """`tell`, waited for. Returns whether the notice is done with (`_send`).

    For a notice remembered as told (`check_troubles`), which must not be
    remembered when it did not go out. On the regular pass's own thread,
    which nobody is waiting on.
    """
    if not _sendable(user_key):
        return False
    return _send(user_key, _payload(KIND, title, body, _opens(medium, item_key)))


def _opens(medium: str, item_key: str) -> dict:
    """What a tap on a request notice opens: the request list, at the request."""
    return {"medium": medium[:200], "itemKey": item_key[:200]}


def _sendable(user_key: str) -> bool:
    """Whether a notice for this account may be tried now.

    Not where the server cannot send or the account did not ask, and not for
    an hour after Jellyfin said it cannot send.
    """
    if not supported() or not wanted(user_key):
        return False
    with _guard:
        return time.monotonic() >= _unavailable_until


def _payload(kind: str, title: str, body: str, data: dict) -> dict:
    return {"Title": title[:120], "Body": body[:600], "Kind": kind,
            "ThreadId": kind, "Data": data}


def _deliver(user_key: str, kind: str, title: str, body: str,
             data: dict) -> threading.Thread | None:
    """Send one notice of this kind, the way every notice here is sent.

    Where `_sendable` allows, and on a thread of its own.
    """
    if not _sendable(user_key):
        return None
    thread = threading.Thread(target=_send,
                              args=(user_key, _payload(kind, title, body, data)),
                              name="request-notice", daemon=True)
    thread.start()
    return thread


def _send(user_key: str, payload: dict) -> bool:
    """Hand one notice to Jellyfin. Returns whether it is done with.

    Done with is on at least one of the account's phones, or an answer that
    trying again would not change: no such account, or nothing failed (no
    phone at all, every phone's token refused for good, or an answer without
    counts, which may well have landed). Not done with is Jellyfin not
    answering, Jellyfin unable to send at all, or every phone failing this
    time (a timeout, Apple busy).
    """
    global _unavailable_until
    try:
        result = jellyfin.notify_user(user_key, payload)
    except jellyfin.PushUnavailable as exc:
        with _guard:
            _unavailable_until = time.monotonic() + UNAVAILABLE_RETRY_SECONDS
        log.warning("request notices: Jellyfin cannot send notifications, so none "
                    "are tried for an hour: %s", exc)
        return False
    except LookupError as exc:
        log.warning("request notice not delivered user=%s: %s", user_key, exc)
        return True
    except jellyfin.JellyfinUnavailable as exc:
        log.warning("request notice not delivered user=%s: %s", user_key, exc)
        return False
    log.info("request notice user=%s %r sent=%s failed=%s dropped=%s", user_key,
             payload["Title"], result.get("Sent"), result.get("Failed"),
             result.get("Dropped"))
    return bool(result.get("Sent")) or not result.get("Failed")


def _named(title: str, item_key: str) -> str:
    return title.strip() or item_key


def approved(user_keys: list[str], keyholder: str, medium: str, item_key: str,
             title: str, state: str) -> None:
    """A keyholder said yes, for everybody it answered."""
    body = f"{keyholder} approved {_named(title, item_key)}."
    said = _STATE_SENTENCES.get(state)
    if said:
        body += " " + said
    for user_key in user_keys:
        tell(user_key, "Request approved", body, medium, item_key)


def declined(user_keys: list[str], keyholder: str, medium: str, item_key: str,
             title: str, reason: str) -> None:
    """A keyholder said no, with their reason when they gave one."""
    body = f"{keyholder} said no to {_named(title, item_key)}."
    reason = reason.strip()
    if reason:
        body += " " + (reason if reason[-1] in ".!?" else reason + ".")
    for user_key in user_keys:
        tell(user_key, "Request declined", body, medium, item_key)


def went_through(user_key: str, medium: str, item_key: str, title: str,
                 outcome: dict) -> None:
    """A waiting ask went through by itself, once the allowance had room."""
    named = _named(title, item_key)
    if "booksAsked" in outcome:
        asked, left = outcome["booksAsked"], outcome.get("booksLeft", 0)
        if not asked:
            return
        body = (f"{asked} more {'book' if asked == 1 else 'books'} of {named} "
                f"{'was' if asked == 1 else 'were'} asked for, now that your "
                "allowance has room.")
        if left:
            body += (f" The other {left} {'waits' if left == 1 else 'wait'} "
                     "for the next room.")
    elif outcome.get("state") == "in_library":
        body = f"{named} is already in the library, so nothing more was needed."
    else:
        body = (f"{named} went through by itself, now that your allowance has "
                "room. It is on its way.")
    tell(user_key, "Request went through", body, medium, item_key)


def settled(user_key: str, medium: str, item_key: str, title: str) -> None:
    """Somebody else asked for what this account was waiting on, so it is coming."""
    tell(user_key, "Request on its way",
         f"{_named(title, item_key)} is on its way. Somebody else asked for it "
         "too, so it no longer needs approving.", medium, item_key)


def arrived(user_key: str, medium: str, items: list[tuple[str, str]]) -> None:
    """Things this account asked for reached the library. `items` is (key, title).

    One notice each, up to a few; more at once are one notice that names the
    first few and counts the rest, so a busy night is one buzz.
    """
    if not items:
        return
    heading = "Ready to watch" if medium in ("movie", "series") else "Ready to listen"
    if len(items) <= MOST_ARRIVALS_NAMED:
        for item_key, title in items:
            tell(user_key, heading, f"{_named(title, item_key)} is in the library.",
                 medium, item_key)
        return
    named = ", ".join(_named(title, item_key)
                      for item_key, title in items[:MOST_ARRIVALS_NAMED])
    more = len(items) - MOST_ARRIVALS_NAMED
    tell(user_key, heading,
         f"{len(items)} things you asked for are in the library: {named} and "
         f"{more} more.", medium, items[0][0])


def _wanting() -> list[str]:
    """Every account that turned notices on."""
    return [key for key, value in store.setting_by_account(SETTING).items()
            if value == "on"]


def check_arrivals(medium: str | None = None) -> int:
    """Look at the requests of everybody who turned notices on. Returns how many.

    Reading somebody's requests is what settles an arrival, and settling one is
    what tells them (`arrived`, called from where arrivals are settled). This
    only makes sure that happens without them opening their list first. The
    descriptions they asked for are looked at after their requests.

    `medium` makes it the quick look `_trigger_tick` asks for when something
    new is in that library: only that medium, only for the accounts waiting on
    one, against a library index read now. The one kept for list reads can be
    a quarter of an hour old, and would not have the new arrival in it.
    Descriptions are left to the regular pass.
    """
    return _arrivals(medium)[0]


def _arrivals(medium: str | None) -> tuple[int, bool]:
    """`check_arrivals`, and whether Jellyfin answered all through it.

    False where it stopped answering before every account was looked at, so
    the quick look that asked keeps its medium for the next tick. Nobody
    waiting is a look finished.
    """
    if not supported():
        return 0, True
    if medium is None:
        _forget_old_description_asks()
    wanting = _wanting()
    if medium is not None:
        wanting = [key for key in wanting if store.outstanding_keys(key, medium)]
    if not wanting:
        return 0, True
    # Here rather than at the top: the request path imports this module.
    from . import media, wants
    from .books import shelves
    try:
        accounts = {account.key: account for account in jellyfin.accounts()}
        if medium in (media.MOVIE, media.SERIES):
            media.refresh_owned()
    except jellyfin.JellyfinUnavailable as exc:
        log.info("arrivals not looked at, Jellyfin is not answering: %s", exc)
        return 0, False
    looked = 0
    for user_key in wanting:
        account = accounts.get(user_key)
        if account is None:
            continue
        try:
            if medium == media.BOOK:
                shelves.refresh_owned(account)
            wants.states(account, medium)
            looked += 1
        except jellyfin.JellyfinUnavailable as exc:
            log.info("arrivals not looked at, Jellyfin is not answering: %s", exc)
            # The descriptions below need it too, so the pass ends here.
            return looked, False
        except Exception as exc:  # noqa: BLE001 - one account failing must not
            # stop everybody after it hearing about their arrivals.
            log.warning("arrivals not looked at user=%s: %r", user_key, exc)
    if medium is None:
        _check_descriptions([accounts[key] for key in wanting if key in accounts])
    return looked, True


def check_troubles() -> int:
    """Tell everybody who turned notices on what went wrong with their downloads.

    A download that failed, finished but could not be added to the library, or
    has stood still for `config.REQUEST_STALLED_HOURS` (`phases.TROUBLE`). Each
    kind of trouble is told once per request: remembered across restarts, so
    the next pass, a queue entry that drops out of one read and is back in the
    next, or the same trouble again with the next download says nothing new
    ("If the status is the same, I don't need to know again", Matt on alerts,
    2026-11-02). A title failing at every retry is one notice, not one a pass;
    the list says where it is now. Another kind of trouble is news. A tool that
    cannot be read now is left out of this pass: not knowing is not a change.

    Not a row of an imported list, as with arrivals. Returns how many troubles
    were told.
    """
    if not supported():
        return 0
    store.forget_settled_troubles()
    wanting = _wanting()
    rows = [row for row in store.waiting_requests(wanting)
            if row["allowance"] != store.IMPORT_POOL]
    if not rows:
        return 0
    assessments = _assessments({row["medium"] for row in rows})
    by_account: dict[str, list] = {}
    for row in rows:
        by_account.setdefault(row["user_key"], []).append(row)
    told = 0
    for user_key, waiting in by_account.items():
        already = store.troubles_told(user_key)
        news = []
        for row in waiting:
            found = assessments.get(row["medium"], {}).get(row["item_key"])
            if found is None or found.phase not in phases.TROUBLE:
                continue
            fact = (row["medium"], row["item_key"], found.phase)
            if fact not in already:
                news.append((row, found, fact))
        if not news:
            continue
        said = _tell_troubles(user_key, news)
        store.record_troubles_told(user_key, said)
        told += len(said)
    return told


def _assessments(waited_on: set[str]) -> dict[str, dict[str, phases.Assessment]]:
    """Each medium's phases, read now, for the media somebody is waiting on."""
    found = {}
    for medium in waited_on:
        # Films and series from their queues; None for music, which has its
        # own word on the list already, and for a tool that cannot say now.
        snapshot = (acquisition.assess_now() if medium == listenarr.MEDIUM
                    else queue_details.assess_now(medium))
        if snapshot is not None:
            found[medium] = snapshot
    return found


def _tell_troubles(user_key: str, news: list) -> list[tuple[str, str, str]]:
    """Tell one account its new troubles. Returns those that went out.

    A notice each, up to a few, and one naming the first few and counting the
    rest past that, as with arrivals. Each is waited for, and only what is
    done with is returned to be remembered (`_send`): one Jellyfin did not
    answer for, or that reached no phone this time, is tried again by the
    next pass, and the hour after Jellyfin said it cannot send puts them off
    rather than losing them.
    """
    if len(news) <= MOST_ARRIVALS_NAMED:
        return [fact for row, found, fact in news
                if _tell_now(user_key, TROUBLE_HEADINGS[found.phase],
                             f"{_named(row['title'], row['item_key'])}: {found.sentence}",
                             row["medium"], row["item_key"])]
    named = ", ".join(_named(row["title"], row["item_key"])
                      for row, _, _ in news[:MOST_ARRIVALS_NAMED])
    more = len(news) - MOST_ARRIVALS_NAMED
    first = news[0][0]
    sent = _tell_now(user_key, "Downloads need a look",
                     f"{len(news)} things you asked for ran into trouble: {named} and "
                     f"{more} more. Your request list says what happened to each.",
                     first["medium"], first["item_key"])
    return [fact for _, _, fact in news] if sent else []


def watch() -> None:
    """Start looking for arrivals, where this server can tell anybody about them."""
    if not supported():
        return
    threading.Thread(target=_arrivals_loop, name="request-arrivals",
                     daemon=True).start()
    log.info("request notices: arrivals and troubles looked for every %d s",
             config.REQUEST_NOTICE_ARRIVAL_SECONDS)
    if config.REQUEST_ARRIVAL_TRIGGER_SECONDS:
        threading.Thread(target=_trigger_loop, name="request-arrival-trigger",
                         daemon=True).start()
        log.info("request notices: library counts compared every %d s",
                 config.REQUEST_ARRIVAL_TRIGGER_SECONDS)


def _arrivals_loop() -> None:
    time.sleep(ARRIVALS_FIRST_DELAY_SECONDS)
    while True:
        with _pass_lock:
            for name, step in (("arrivals", check_arrivals),
                               ("troubles", check_troubles)):
                try:
                    step()
                except Exception as exc:  # noqa: BLE001 - the thread must not
                    # die, or arrivals and troubles silently stop being told.
                    log.warning("%s pass failed: %s", name, exc)
        time.sleep(config.REQUEST_NOTICE_ARRIVAL_SECONDS)


def _trigger_loop() -> None:
    while True:
        time.sleep(config.REQUEST_ARRIVAL_TRIGGER_SECONDS)
        try:
            _trigger_tick(time.monotonic())
        except Exception as exc:  # noqa: BLE001 - the thread must not die; the
            # regular pass would still tell arrivals, only later.
            log.warning("arrival trigger failed: %s", exc)


def _trigger_tick(now: float) -> list[str]:
    """Compare the library's counts with the last ones, and look where something arrived.

    A count that moved marks its medium; the look comes at the first tick it
    holds still, a minute or so later, by when Jellyfin has had time to say
    what the new item is -- its count moves before its ids are filled in. A
    medium that keeps moving is looked at every TRIGGER_BUSY_SECONDS while it
    does, and once more when it stops. A look Jellyfin cut short is tried
    again at the next tick. The first tick only remembers. Returns the media
    looked at.
    """
    global _trigger_counts
    if not _wanting():
        return []
    try:
        counts = jellyfin.library_counts()
    except jellyfin.JellyfinUnavailable as exc:
        log.info("library counts not read, Jellyfin is not answering: %s", exc)
        return []
    previous, _trigger_counts = _trigger_counts, counts
    if previous is None:
        return []
    due = []
    for medium, count in counts.items():
        since = _trigger_pending.get(medium)
        if previous.get(medium) != count:
            if since is None:
                _trigger_pending[medium] = now
            elif now - since >= TRIGGER_BUSY_SECONDS:
                due.append(medium)
                _trigger_pending[medium] = now
        elif since is not None:
            due.append(medium)
    for medium in due:
        log.info("library count moved, looking for %s arrivals", medium)
        try:
            with _pass_lock:
                answered = _arrivals(medium)[1]
        except Exception:
            # Something nobody foresaw: not tried again every minute. The loop
            # logs it, and the regular pass still looks.
            _trigger_pending.pop(medium, None)
            raise
        if not answered:
            # Kept, so the next tick looks again whether or not the count moves.
            log.info("%s arrivals not all looked at; the next tick looks again", medium)
        elif counts[medium] == previous.get(medium):
            # Looked at once it held still: done with until it moves again.
            _trigger_pending.pop(medium, None)
    return due


def new_in_series(user_key: str, series_title: str, book_title: str,
                  asin: str, state: str) -> None:
    """A book came out in a series this account follows, and was asked for."""
    if state == "on_its_way":
        body = f"{book_title} is out, so it has been asked for."
    elif state == "waiting_for_approval":
        body = (f"{book_title} is out. It is past today's limit, so it waits "
                "for approval, or goes through by itself when your allowance "
                "frees up.")
    else:
        return
    tell(user_key, f"New in {series_title}", body, "book", asin)


def asked_for_description(user_key: str, item_id: str, item: dict) -> None:
    """Remember who asked for a title's description, to tell them when it is ready.

    A film or an episode only. describarr says what became of one file
    (`describarr.OUTCOME_TYPES`), and a series or a season is a folder with an
    answer for each episode, which no one notice could follow. Remembered
    whether or not this account has turned notices on yet, so turning them on
    after asking still tells them; never where this server sends none at all.
    """
    if not supported():
        return
    kind = item.get("Type", "")
    if kind not in describarr.OUTCOME_TYPES:
        return
    title = item.get("Name", "")
    series = item.get("SeriesName", "")
    if kind == "Episode" and series:
        title = f"{series}, {title}"
    store.ask_description(user_key, item_id, title)


def description_ready(user_key: str, item_id: str,
                      title: str) -> threading.Thread | None:
    """The description this account asked for is there.

    Returns the thread sending it, or None when nothing is sent. The item goes
    as `item`, because the fork refuses `itemId` from any service but itself.
    """
    return _deliver(user_key, DESCRIBED_KIND, "Audio description is ready",
                    f"{_named(title, item_id)} has audio description now.",
                    {"item": item_id[:200]})


def _forget_old_description_asks() -> None:
    """Forget every ask for a description older than DESCRIPTION_WAIT_DAYS.

    Every account's, not only those the pass looks at: an ask from somebody
    who never turned notices on, or whose account is gone, would otherwise be
    kept for ever.
    """
    cutoff = time.time() - DESCRIPTION_WAIT_DAYS * 24 * 3600
    forgotten = store.prune_description_asks(cutoff)
    if forgotten:
        log.info("description asks forgotten after %d days of waiting: %d",
                 DESCRIPTION_WAIT_DAYS, forgotten)


def _check_descriptions(accounts: list[jellyfin.User]) -> None:
    """Tell these accounts about the descriptions they asked for that are ready.

    describarr says what became of each title, by the file Jellyfin has for
    it. Either of them not answering ends this look with every ask kept, for
    the next pass to ask again. Anything else going wrong with one title costs
    only that title, and only this time: describarr answering with an error
    about one file is that file's trouble, not describarr being away, and
    ending the look there would hold up every title after it on every pass.
    """
    if not describarr.configured():
        return
    for account in accounts:
        for ask in store.description_asks(account.key):
            try:
                _check_description(account, ask)
            except jellyfin.JellyfinUnavailable as exc:
                log.info("descriptions not looked at, Jellyfin is not answering: %s",
                         exc)
                return
            except httpx.TransportError as exc:
                log.info("descriptions not looked at, describarr is not answering: %s",
                         exc)
                return
            except Exception as exc:  # noqa: BLE001 - one title failing must not
                # stop everybody after it hearing about theirs.
                log.warning("description not looked at user=%s item=%s: %r",
                            account.key, ask["item_id"], exc)


def _check_description(account: jellyfin.User, ask) -> None:
    """Tell, forget, or keep waiting on one title somebody asked to have described."""
    item_id = ask["item_id"]
    item = jellyfin.item_with_path(item_id, account.id)
    # Gone from the library, or from the disk: nothing will be described, and
    # describarr answers a file with no path with an error, not an outcome.
    if item is None or not (item.get("Path") or "").strip():
        store.drop_description_ask(account.key, item_id)
        log.info("description ask forgotten, no longer in the library user=%s item=%s",
                 account.key, item_id)
        return
    found = describarr.outcome(item)
    state = found["state"]
    if state in DESCRIPTION_READY:
        # Kept when nothing could be sent, so the hour after Jellyfin said it
        # cannot send puts the notice off rather than losing it.
        if description_ready(account.key, item_id, ask["title"]) is not None:
            store.drop_description_ask(account.key, item_id)
        return
    if state in DESCRIPTION_GAVE_UP:
        # Only the ask this answer was about: somebody asking again meanwhile
        # sent describarr a new request, which may yet succeed. A ready
        # description answers any ask for it, so that branch drops whichever.
        store.drop_description_ask(account.key, item_id, ask["asked_at"])
        log.info("description ask forgotten, describarr said %s user=%s item=%s "
                 "detail=%s", state, account.key, item_id, found["detail"])
    # Anything else is working, queued or not known yet, and waits.
