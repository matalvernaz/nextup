"""Books, in the request API's vocabulary.

The other three media are thin: a search, an add, and an arrival test against
a provider id. Books are not, and the difference is not incidental.

* A book does not arrive under the ASIN it was asked for. The marketplace it
  was found in and the tagger's marketplace issue different ASINs for the same
  edition, so arrival is decided on the title with an author to agree with it.
* Asking for a series is a bounded batch of individual requests, decided
  against the library rather than against Listenarr, and it answers with a
  sentence because the screen that asked has no row to put it on.

Both of those were got right once, in code that is now `app.books.wants` and
`app.books.series`. This module hands the whole medium to them rather than
reproducing either as another arm of a `if medium ==` chain in the shared
request path, where they would be a second chance to get them wrong.
"""
from .. import held, jellyfin, logs
from . import search as book_search
from . import series as book_series
from . import shelves, wants

log = logs.get("books.adapter")

#: What "ask for the rest of a series" is called on the wire, alongside the
#: ordinary `book`. A unit and not a separate endpoint, because to somebody
#: using the page it is the same control with a different scope -- the way
#: music has artist, album and track.
SERIES_UNIT = "series"


class Denied(Exception):
    """Refused before anything was asked for. Carries what to say."""


def search_hits(user: jellyfin.User | None, query: str,
                unit: str = "book") -> list[dict]:
    """Catalogue hits, in the shape the shared search results template reads.

    An owned book is marked rather than dropped. On a recommendation shelf an
    owned book is noise; to somebody typing its title it is the answer.
    """
    if user is None:
        # Every other medium can answer without knowing who is asking. This one
        # cannot: what is already owned is read with the caller's own play
        # state attached, and there is nothing sensible to substitute.
        log.warning("book search asked for with no caller; returning nothing")
        return []
    if unit == SERIES_UNIT:
        return _series_hits(user, query)
    return [_as_hit(row) for row in book_search.search(user, query)]


def _series_hits(user: jellyfin.User, query: str) -> list[dict]:
    """Series the library could be asked to fill in, as searchable rows.

    A plan rather than a catalogue lookup: the question is not "does this
    series exist" but "what of it is missing here", and `series.plan` answers
    that against the library. One row per series the name could mean, so an
    ambiguous name offers its choices instead of nothing (`series.plans_for`).
    """
    try:
        plans = book_series.plans_for(user, query)
    except book_series.Unavailable as exc:
        log.info("series search unresolved query=%r (%s)", query, exc)
        return []
    return [_series_hit(planned, query) for planned in plans]


def _series_hit(planned: dict, query: str) -> dict:
    name = planned.get("series") or query.strip()
    # `plan` answers with the rows themselves, not counts, on all three of
    # these. Reading one of them as a number was how this path came to raise
    # TypeError for every series that actually had a gap -- which is to say,
    # in the only case it exists for.
    missing = len(planned.get("missing") or ())
    have = book_series._distinct_books(planned.get("have") or [])
    on_order = book_series._distinct_books(planned.get("onOrder") or [])
    other_version = len(planned.get("otherVersion") or ())
    return {
        "medium": "book",
        "unit": SERIES_UNIT,
        # The key is the name that planned this and will re-plan it when the
        # row is acted on; the title is what the catalogue calls it. They differ
        # whenever somebody typed a shorter name than Audible's, and the row has
        # to say which series ten books are about to come from.
        "itemKey": name,
        "title": planned.get("catalogueName") or name,
        "year": "",
        "authors": [],
        # Owned when there is nothing left to ask for. A series row is not a
        # book: what "owned" means for it is that the library already holds
        # everything Audible lists.
        "owned": missing == 0,
        "overview": book_series.state_sentence(
            have, on_order, missing, other_version,
            planned.get("otherVersionReason") or book_series.OTHER_VERSION_REASON),
    }


def _as_hit(row: dict) -> dict:
    """One audiobook, as the shared results list expects a hit to look.

    `itemKey` and `overview` are the shared names, spelled the way `radarr`,
    `sonarr` and `buskarr` spell them. They were `item_key` and `detail` here,
    which is not a style difference: the results template reads `itemKey` into
    the hidden field its Ask button posts, so every book hit posted an empty
    identifier and came back refused.
    """
    return {
        "medium": "book",
        "unit": "book",
        "itemKey": row.get("asin") or "",
        "title": row.get("title") or "",
        "year": "",
        "authors": row.get("authors") or [],
        "artist": ", ".join(row.get("authors") or []),
        # An audiobook is chosen by who reads it as much as by who wrote it,
        # and this library has three narration series of one book series.
        "narrators": row.get("narrators") or [],
        "owned": bool(row.get("owned")),
        # Already asked for by this account. The other three media have no such
        # state on a search hit; a book does, because `search` reads the ledger
        # to build it, and dropping it made a book already on order look
        # askable.
        "requested": bool(row.get("requested")),
        # A search row's other versions, said in one sentence, where it has no
        # blurb of its own: "Also a GraphicAudio dramatization, in your
        # GraphicAudio library." (books.versions.summary)
        "overview": row.get("description") or row.get("versionSummary") or "",
        **{key: row[key] for key in ("imageUrl", "thumbnailUrl") if row.get(key)},
    }


def want(user: jellyfin.User, item_key: str, unit: str, hit: dict,
         over_limit: bool = False, approved: bool = False, *,
         direct_book: bool = False) -> tuple[str, str]:
    """Ask for one book, or for the rest of one series.

    `over_limit` and `approved` as on the shared path. A book series held for
    a keyholder carries its anchor and how many books were waiting in `hit`,
    which is where approving it finds them again.
    """
    if unit == SERIES_UNIT:
        count = hit.get("count")
        return _want_series(user, item_key, hit.get("anchorItemId") or None,
                            over_limit, approved,
                            count if isinstance(count, int) and count > 0 else None)
    # Only named when set, as `wants.want` itself does for `add`: the
    # existing callers and their test doubles know this by its short shape.
    extra: dict = {}
    if isinstance(hit.get("metadata"), dict):
        extra["metadata"] = hit["metadata"]
    if over_limit:
        extra["over_limit"] = True
    if approved:
        extra["approved"] = True
    elif direct_book and unit == "book":
        extra["direct_book"] = True
    try:
        state, message = wants.want(user, item_key, hit.get("title", ""),
                                    **extra)
    except wants.Denied as denied:
        raise Denied(str(denied)) from denied
    shelves.forget_asin(item_key)
    return state, message


def _want_series(user: jellyfin.User, name: str,
                 anchor_item_id: str | None = None, over_limit: bool = False,
                 approved: bool = False,
                 limit: int | None = None) -> tuple[str, str]:
    try:
        outcome = book_series.want_series(
            user, name.strip(), anchor_item_id, over_limit=over_limit,
            approved=approved, limit=limit,
            # A person asking for the series follows it; a keyholder's yes
            # only finishes an ask they made earlier, and already followed.
            follow=not approved)
    except book_series.NotASeries as exc:
        raise Denied(str(exc)) from exc
    except book_series.Unresolvable as exc:
        raise Denied(str(exc)) from exc
    except book_series.Unavailable as exc:
        raise Denied(str(exc)) from exc
    except wants.Denied as denied:
        raise Denied(str(denied)) from denied
    # The sentence is the answer here, not a row: a series request becomes
    # several ledger rows and none of them is the thing that was asked for.
    # Waiting only when nothing at all went through; otherwise the sentence
    # says what is waiting.
    state = (held.WAITING_FOR_APPROVAL
             if outcome.get("waitingForApprovalCount") and not outcome.get("requested")
             else wants.ON_ITS_WAY)
    return state, outcome.get("message") or "Asked for."


def cancel(user: jellyfin.User, item_key: str) -> tuple[bool, str]:
    """Take one book off this account's list, and stop looking for it."""
    return wants.cancel(user, item_key)


def states(user: jellyfin.User) -> list[dict]:
    """This account's book requests, in the shared request shape.

    Arrival for a book is not a provider-id match and cannot be made into one.
    The ASIN a book was asked for is the one issued by whichever marketplace
    it was found in, and the tagger writes the one the *other* store issued for
    the same edition -- so the two never meet, and arrival is decided on the
    title with an author to agree with it. That is what `books.wants.states`
    does, against the library index the engine builds anyway.
    """
    try:
        owned = shelves.owned_index(user)
    except jellyfin.JellyfinUnavailable as exc:
        # Reported unsettled rather than raised. Every other medium's state is
        # perfectly knowable, and letting this one take the request list away
        # loses somebody's outstanding films and series because a listing of
        # three and a half thousand audiobooks timed out.
        log.warning("book arrivals not settled: %s", exc)
        owned = None
    return [{
        "itemKey": row["asin"],
        "medium": "book",
        "unit": "book",
        "title": row["title"],
        "year": "",
        "state": row["state"],
        "requestedAt": row["requested_at"],
        **{key: row[key] for key in ("imageUrl", "thumbnailUrl") if row.get(key)},
    } for row in wants.states(user.key, owned)]
