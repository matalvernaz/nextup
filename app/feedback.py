"""Taking one mark from a client, and telling every shelf it changes.

The marks themselves, their weights and their rules are in `taste`; this is
the one place a request reaches them from, shared by the request API and the
audiobook route the book screen still speaks. Kept apart from `taste` because
it has to know every medium's shelves, and those import `taste` themselves.
"""
from . import logs, podcasts, recommendations, taste
from .books import shelves as book_shelves
from .books import store as book_store
from .jellyfin import User

log = logs.get("feedback")


def take(user: User, medium: str, item_key: str, surface: str,
         opinion: str, had: bool, title: str = "",
         recommendation_id: str | None = None,
         if_revision: int | None = None) -> dict:
    """Store one mark, start the rebuilds it calls for, and answer both states.

    Raises `taste.Invalid` for a mark that could never match anything, and
    `taste.Changed` for an Undo (`if_revision`) of a mark changed since.

    The rebuilds run behind this answer. The shelves already cached are
    filtered against the marks on every read, so what was just hidden is gone
    from the next one; how the rest re-rank arrives once the rebuild has.
    """
    taste.check(medium, surface, item_key, opinion)
    key = item_key.strip()
    details: dict = {}
    # What the catalogue said about something the library does not hold,
    # taken from the shelf it was offered on, so the mark can count for its
    # genres, people and blurb. Nothing to keep for a mark being taken back.
    if surface == taste.CATALOGUE and (opinion or had):
        if medium == "podcast":
            details = podcasts.catalogue_details(user, key)
        elif medium == "book":
            details = book_shelves.suggestion_details(user, key)
    # A library book's title, authors and ASIN, so the mark also finds the
    # same book in another edition: the other marketplace's, offered as a
    # suggestion. Without authors it matches by id and ASIN only.
    elif medium == "book" and (opinion or had):
        details = book_shelves.owned_details(user, key)
    previous, current = taste.record(
        user.key, medium, key, surface, opinion, had,
        title or str(details.get("title") or ""), details,
        if_revision=if_revision)

    if medium == "book":
        # Beside the book screen's other outcomes, so a later look at what
        # became of a run's suggestions sees these too.
        action = "+".join(part for part in (opinion, "had" if had else "") if part)
        book_store.record_feedback(user.key, key, action or "clear", recommendation_id)
        # The playlist is published from the cached shelf, so the next read
        # writes it again, against the marks as they stand then.
        book_shelves.playlist_owed(user)
        book_shelves.rebuild_after_mark(user)
    else:
        recommendations.rebuild_after_mark(user, medium)
        if medium == "podcast":
            podcasts.rebuild_catalogue_after_mark(user)
    return _outcome(medium, key, surface, previous, current)


def _outcome(medium: str, key: str, surface: str,
             previous: "taste.Mark | None", current: taste.Mark) -> dict:
    """One mark's answer: the state now, and the state before, which posted back is Undo."""
    before = previous.state() if previous is not None else {
        "opinion": taste.NO_OPINION, "had": False}
    return {
        "medium": medium,
        "itemKey": key,
        "surface": surface,
        "opinion": current.opinion,
        "had": current.had,
        # What Undo sends back as `ifRevision`, so it only ever takes back
        # this change and never a later one.
        "revision": current.revision,
        "previous": before,
    }


#: The most marks one request may carry. The longest series in this library
#: runs to about 160 parts; a client with more than this sends them in turn.
MANY_LIMIT = 300


def answers(user: User, medium: str) -> dict:
    """Everything one account has said in one medium that still says something.

    What a client shows beside each thing in its own lists: "liked it" next to
    a book in the library, say. A mark taken back is left out, being as good
    as never made to anybody reading a list. `revision` is the newest change,
    taken back ones included, so a client holding a copy can tell it is behind
    without comparing rows.
    """
    if medium not in taste.MEDIA:
        raise taste.Invalid(f"Suggestions cannot be marked for {medium!r}.")
    found = [mark for mark in taste.marks(user.key, medium) if mark.active]
    rows = []
    for mark in found:
        row = {"itemKey": mark.item_key, "surface": mark.surface,
               "opinion": mark.opinion, "had": mark.had, "revision": mark.revision}
        # A book's ASIN where it is known, so a client can find a mark made on
        # one edition beside the other: the suggestion's own key, or what the
        # library book carried when it was marked.
        asin = (mark.item_key if medium == "book" and mark.surface == taste.CATALOGUE
                else str(mark.details.get("asin") or ""))
        if medium == "book" and asin:
            row["asin"] = asin.strip().upper()
        rows.append(row)
    return {"medium": medium, "revision": taste.revision(user.key, medium),
            "marks": rows}


def _entry(raw) -> tuple[str, str, str, bool, str, int | None]:
    """One mark of several, as (itemKey, surface, opinion, had, title, ifRevision)."""
    if not isinstance(raw, dict):
        raise taste.Invalid("Each mark has to be an object.")
    key = raw.get("itemKey")
    surface = raw.get("surface", taste.OWNED)
    opinion = raw.get("opinion", taste.NO_OPINION)
    had = raw.get("had", False)
    title = raw.get("title", "")
    if_revision = raw.get("ifRevision")
    if not isinstance(key, str) or not isinstance(surface, str) \
            or not isinstance(opinion, str) or not isinstance(title, str):
        raise taste.Invalid("Each mark needs an itemKey, and words where words go.")
    if not isinstance(had, bool):
        raise taste.Invalid("`had` is true or false.")
    if if_revision is not None and (
            isinstance(if_revision, bool) or not isinstance(if_revision, int)):
        raise taste.Invalid("`ifRevision` is the revision a mark was given.")
    return key.strip(), surface, opinion, had, title, if_revision


def take_many(user: User, medium: str, entries: list) -> list[dict]:
    """Store several marks in one go, start one rebuild, and answer each as `take` does.

    For one answer given to many things at once: "liked it" on a book series
    in the library is that answer on every book of it. Every entry is checked
    before any is written, so one that could never match anything refuses the
    lot rather than leaving half a series marked.

    An entry with `ifRevision` is an Undo of that one mark. One changed since
    somewhere else is left alone and answered `changed`, and the rest still go
    through: taking back a series answer should not fail outright on the one
    book somebody answered differently on another phone in the meantime.

    Each entry: `itemKey`, `surface` ("owned" when absent), `opinion`, `had`,
    and optionally `title` and `ifRevision`. Answers come back in the order
    the entries were sent.
    """
    if not isinstance(entries, list) or not entries:
        raise taste.Invalid("Send at least one mark.")
    if len(entries) > MANY_LIMIT:
        raise taste.Invalid(f"At most {MANY_LIMIT} marks can be sent at once.")
    parsed = [_entry(raw) for raw in entries]
    seen: set[str] = set()
    for key, surface, opinion, _had, _title, _revision in parsed:
        taste.check(medium, surface, key, opinion)
        if key in seen:
            # Two states for one thing in one request would each answer the
            # other as "before", and no Undo could put back what was there.
            raise taste.Invalid("Each thing can be marked once per request.")
        seen.add(key)

    # The same details `take` keeps with a mark, gathered for the lot: one
    # Jellyfin read for the library books rather than one each.
    owned_books = [key for key, surface, opinion, had, _t, _r in parsed
                   if medium == "book" and surface == taste.OWNED and (opinion or had)]
    owned = book_shelves.owned_details_many(user, owned_books) if owned_books else {}

    answered: list[dict] = []
    written: list[str] = []
    for key, surface, opinion, had, title, if_revision in parsed:
        details: dict = {}
        if surface == taste.CATALOGUE and (opinion or had):
            if medium == "podcast":
                details = podcasts.catalogue_details(user, key)
            elif medium == "book":
                details = book_shelves.suggestion_details(user, key)
        elif medium == "book" and (opinion or had):
            details = owned.get(key, {})
        try:
            previous, current = taste.record(
                user.key, medium, key, surface, opinion, had,
                title or str(details.get("title") or ""), details,
                if_revision=if_revision)
        except taste.Changed as exc:
            answered.append({"medium": medium, "itemKey": key, "surface": surface,
                             "changed": True, "detail": str(exc)})
            continue
        written.append(key)
        if medium == "book":
            action = "+".join(part for part in (opinion, "had" if had else "") if part)
            book_store.record_feedback(user.key, key, action or "clear", None)
        answered.append(_outcome(medium, key, surface, previous, current))

    if written:
        # One rebuild for the lot. Each would have asked for its own, and the
        # rebuilds coalesce, but asking once says what this is: one change.
        if medium == "book":
            book_shelves.playlist_owed(user)
            book_shelves.rebuild_after_mark(user)
        else:
            recommendations.rebuild_after_mark(user, medium)
            if medium == "podcast":
                podcasts.rebuild_catalogue_after_mark(user)
    log.info("marks user=%s medium=%s sent=%d written=%d",
             user.key, medium, len(parsed), len(written))
    return answered
