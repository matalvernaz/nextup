"""The book engine's view of the one store.

Two things live here. The first is a translation: the audiobook code asks
about ASINs and this hands those questions to the shared ledger as
``medium='book'`` rows. Keeping the translation in one small module meant the
engine, the shelves, the series planner and the request path all moved between
services without a single call site changing, so a failure during the merge
could only be in one of these functions.

The second is the small amount of state that is genuinely book-only and has no
counterpart in film or television: the run log, the ranked snapshots that make
a later request attributable to the run that suggested it, and the feedback
those snapshots are matched against.

The caches -- the Audible similarity graph, the cached products, the ASIN
aliases, the shelves, the document vectors -- are re-exported from the shared
store unchanged. They were never keyed by medium and there is nothing to
translate.
"""
import json
import time
from dataclasses import dataclass, field
from uuid import UUID

from .. import config, store
from ..store import (  # noqa: F401  (re-exported for the book engine)
    db,
    dismiss,
    dismissed_asins,
    forget_shelf,
    get_audible_alias,
    get_product,
    get_stamp,
    fulfilled_book_requests,
    put_stamp,
    users_awaiting_books,
    get_shelf,
    get_sims,
    get_vectors,
    init,
    key_lock,
    rekey_users,
    put_audible_alias,
    put_product,
    put_shelf,
    put_sims,
    user_setting,
    put_vectors,
    shelf_keys,
    user_key_scheme,
)

#: The medium every row written through this module belongs to.
MEDIUM = "book"

#: Books have one unit here. Asking for a whole series is a separate path that
#: records one row per book, because a series is not acquired as one thing.
UNIT = "book"


def _authors_of(payload) -> list[str]:
    """The stored author list. Empty for a row written before the column."""
    if not payload:
        return []
    try:
        names = json.loads(payload)
    except ValueError:
        return []
    if not isinstance(names, list):
        return []
    return [n for n in names if isinstance(n, str) and n]


def record_request(user_key: str, asin: str, title: str,
                   authors: list | tuple = (), cost: int = 1,
                   allowance: str = "", *, direct_book: bool = False) -> bool:
    """Log that this account asked for a book. True when it is a new request.

    Idempotent on purpose: a second tap on the same book must not restart the
    "still looking" clock or spend another day's allowance.

    The title and authors are kept because the ASIN is not enough to recognise
    the book when it lands. It arrives tagged with whichever ASIN the other
    marketplace issued for the same edition, so arrival is decided on the title
    with an author to agree with it.

    `cost` and `allowance` are for a book a keyholder approved past the
    asker's limit, which is recorded free under its own pool.
    """
    return store.record(user_key, MEDIUM, asin, UNIT, title, "", cost, "",
                        authors=json.dumps(list(authors)), allowance=allowance,
                        direct_book=direct_book)


@dataclass(frozen=True)
class DirectBookRequest:
    """A single submission, captured before work that could outlive it."""

    user_key: str
    asin: str
    generation: str = field(repr=False)


_DIRECT_REQUEST = (
    "SELECT direct_book_request_id FROM requests "
    "WHERE user_key=? AND medium='book' AND item_key=? AND unit='book' "
    "AND fulfilled_at IS NULL AND provisional=0 AND allowance='' "
    "AND direct_book_request_id<>''")


def _valid_generation(value: str) -> bool:
    if not isinstance(value, str) or len(value) != 32:
        return False
    try:
        generation = UUID(value)
    except ValueError:
        return False
    return generation.version == 4 and generation.hex == value


def capture_direct_request(user_key: str, asin: str) -> DirectBookRequest | None:
    """Only a new authenticated submission records a generation."""
    with db() as conn:
        row = conn.execute(_DIRECT_REQUEST, (user_key, asin)).fetchone()
    if row is None or not _valid_generation(row["direct_book_request_id"]):
        return None
    return DirectBookRequest(user_key, asin, row["direct_book_request_id"])


def still_direct_request(captured: DirectBookRequest | None) -> bool:
    """Recheck the earlier capture, even if a replacement has the same time.

    This only answers for the instant of the read. A future write would need
    the same condition in its own transaction.
    """
    if captured is None or not _valid_generation(captured.generation):
        return False
    with db() as conn:
        return conn.execute(
            _DIRECT_REQUEST + " AND direct_book_request_id=?",
            (captured.user_key, captured.asin, captured.generation)).fetchone() is not None


def _as_request(row) -> dict:
    return {"asin": row["item_key"], "title": row["title"],
            "authors": _authors_of(row["authors"]),
            "requested_at": row["requested_at"],
            "fulfilled_at": row["fulfilled_at"],
            "allowance": row["allowance"]}


def requests_for(user_key: str) -> list[dict]:
    """This account's book requests worth showing: outstanding, plus arrived.

    An arrival is the news, so a fulfilled row stays up for a while and then
    falls off by itself -- the same `ARRIVED_VISIBLE_HOURS` window films,
    series and music have used all along. This asked for everything since the
    epoch, so a book that landed a year ago was still on the list, and the
    service had two answers to what a request list is.
    """
    window = time.time() - config.ARRIVED_VISIBLE_HOURS * 3600
    return [_as_request(row) for row in store.active(user_key, MEDIUM, window)]


def request_row(user_key: str, asin: str) -> dict | None:
    """One request, however old, or None.

    Deliberately not filtered by the window above. That one decides what is
    worth putting on a screen; this one decides whether asking again would be a
    second request, and a row that has scrolled off a list is still a row.
    """
    row = store.get(user_key, MEDIUM, asin)
    return _as_request(row) if row is not None else None


def requests_since(user_key: str, cutoff: float) -> int:
    """How many books this account has asked for since `cutoff`.

    Drives the daily cap. Sums cost rather than counting rows, which for books
    is the same number -- every book costs one -- but keeps the arithmetic in
    one place for the day a book series is priced like a music artist.
    """
    return store.spent_today(user_key, MEDIUM, cutoff)


def daily_cap(user_key: str, configured: int) -> int:
    """This account's book allowance: its own where a keyholder set one."""
    return store.daily_cap(user_key, MEDIUM, configured)


def fulfil_requests(user_key: str, asins: set) -> set[str]:
    """Stop the clock on requests whose book has since reached the library.

    Returns the ASINs this call closed (`store.mark_arrived`).
    """
    return store.mark_arrived(user_key, MEDIUM, set(asins))


def forget_request(user_key: str, asin: str) -> bool:
    """Erase one request. True when there was one to erase.

    A delete rather than another timestamp column: an abandoned request is not
    a state the shelf has anything to say about, and leaving the row would keep
    it counting against the day's allowance for a book nobody is getting.
    """
    return store.forget(user_key, MEDIUM, asin)


def release_request(user_key: str, asin: str) -> tuple[bool, set]:
    """Drop one book request and say who else is still waiting on it."""
    return store.release(user_key, MEDIUM, asin)


def outstanding_request_users(asin: str) -> set:
    """Every account still waiting on this book, including the one asking.

    Cancelling calls an acquisition off, and the row in Listenarr belongs to
    the household rather than to whoever asked last. The shared helper excludes
    the caller, which is the right question for "may I delete this"; this is
    the wider one the book path asks.
    """
    with db() as conn:
        rows = conn.execute(
            "SELECT user_key FROM requests WHERE medium=? AND item_key=? "
            "AND fulfilled_at IS NULL", (MEDIUM, asin)).fetchall()
    return {row["user_key"] for row in rows}


def ordered_asins() -> set:
    """Every book still on order for the household: any account, unfulfilled.

    What "already being looked for" means, and nothing more. `suppressed_asins`
    is the wider net the shelf uses and folds in dismissals and fulfilled
    requests; read as "on order" it would tell somebody a book they hid is on
    its way.
    """
    return store.outstanding_item_keys(MEDIUM)


def ordered_titles() -> list[str]:
    """The titles of every book still on order for the household.

    The same set as `ordered_asins`, named instead of numbered, for a caller
    comparing against another marketplace's listing.
    """
    return store.outstanding_titles(MEDIUM)


def suppressed_asins(user_key: str) -> set:
    """Every acquisition, plus the books this account has hidden.

    Requests are suppressed for everyone rather than only for the person who
    made them: Listenarr is shared, so a book one listener asks for is acquired
    once and should not still be offered to the other nine as if it were
    unowned.
    """
    cutoff = time.time() - config.DISMISS_TTL_DAYS * 86400
    with db() as conn:
        rows = conn.execute(
            "SELECT item_key AS asin FROM requests WHERE medium=? "
            "UNION SELECT asin FROM dismissed "
            "WHERE user_key=? AND dismissed_at>?",
            (MEDIUM, user_key, cutoff)).fetchall()
    return {row["asin"] for row in rows}


def undismiss(user_key: str, asin: str) -> bool:
    """Remove this account's active dismissal. True when one existed."""
    return store.restore(user_key, asin)


# --- The run log, and what makes a request attributable ----------------------


def start_run(user_key: str) -> int:
    with db() as conn:
        cur = conn.execute("INSERT INTO runs(user_key,started_at) VALUES(?,?)",
                           (user_key, time.time()))
        return cur.lastrowid


def finish_run(run_id: int, seeds: int, owned: int, unowned: int,
               note: str = "") -> None:
    with db() as conn:
        conn.execute(
            "UPDATE runs SET finished_at=?, seeds=?, owned=?, unowned=?, "
            "note=? WHERE id=?",
            (time.time(), seeds, owned, unowned, note, run_id))


def record_recommendations(run_id: int, user_key: str, surface: str,
                           rows: list[dict], ranker_version: str) -> None:
    """Persist the ranked rows needed to attribute later feedback."""
    now = time.time()
    values = []
    for rank, row in enumerate(rows, start=1):
        recommendation_id = row.get("recommendation_id")
        item_key = row.get("id") if surface == "owned" else row.get("asin")
        if not recommendation_id or not item_key:
            continue
        values.append((recommendation_id, run_id, user_key, surface, item_key,
                       rank, float(row.get("score") or 0),
                       row.get("source") or "unknown",
                       json.dumps(row.get("why") or []), ranker_version, now))
    if not values:
        return
    with db() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO recommendation_items("
            "recommendation_id,run_id,user_key,surface,item_key,rank,score,"
            "source,reasons,ranker_version,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)", values)


def record_feedback(user_key: str, asin: str, action: str,
                    recommendation_id: str | None = None) -> None:
    """Record an outcome, accepting attribution only for this account's ASIN.

    An unvalidated `recommendation_id` is dropped rather than stored: it is
    supplied by the caller, and a row claiming one account acted on another's
    recommendation would quietly corrupt every comparison made from this table.
    """
    validated = None
    with db() as conn:
        if recommendation_id:
            row = conn.execute(
                "SELECT 1 FROM recommendation_items "
                "WHERE recommendation_id=? AND user_key=? AND item_key=?",
                (recommendation_id, user_key, asin)).fetchone()
            if row:
                validated = recommendation_id
        conn.execute(
            "INSERT INTO feedback_events("
            "user_key,asin,action,recommendation_id,occurred_at) "
            "VALUES(?,?,?,?,?)",
            (user_key, asin, action, validated, time.time()))


def prune_attribution() -> None:
    """Bound attribution history without orphaning surviving feedback."""
    cutoff = time.time() - config.ATTRIBUTION_RETENTION_DAYS * 86400
    with db() as conn:
        conn.execute("DELETE FROM feedback_events WHERE occurred_at<?", (cutoff,))
        conn.execute(
            "DELETE FROM recommendation_items AS recommendation "
            "WHERE created_at<? AND NOT EXISTS ("
            "SELECT 1 FROM feedback_events AS feedback "
            "WHERE feedback.recommendation_id="
            "recommendation.recommendation_id)", (cutoff,))
        # The run log alongside them. Nothing reads further back than the last
        # finished run per account, and a row per rebuild per account is the
        # one table here that otherwise only grows. Unfinished rows go too
        # once they are older than the cutoff: a run that never finished is a
        # process that died mid-rebuild, and it will never be completed now.
        conn.execute("DELETE FROM runs WHERE started_at<?", (cutoff,))


def last_run(user_key: str):
    """The most recent finished run for this account, or None."""
    with db() as conn:
        return conn.execute(
            "SELECT * FROM runs WHERE user_key=? AND finished_at IS NOT NULL "
            "ORDER BY id DESC LIMIT 1", (user_key,)).fetchone()
