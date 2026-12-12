"""The audiobook service's own protocol, still answered.

Every EchoFin build in the field derives its audiobook address as
``<companion>/nextread`` or ``<jellyfin origin>/nextread`` and speaks the shape
that service published. Those builds do not update themselves, and a TestFlight
one expires rather than upgrading, so the shape has to keep working after the
merge or the books half of those apps simply stops.

Most of this is **not a translation**. ``/shelves`` and ``/summary`` have no
counterpart in the request API -- they are the audiobook service's own handlers,
moved here and mounted under their old prefix, calling the same engine from its
new home in ``app.books``. What did change is only what had to: identity comes
from ``api.caller`` rather than a second copy of the token cache, the library
ids come from the merged registry's book medium, and the daily cap is
``BOOK_DAILY_CAP``.

Retired when the last build that needs it is gone. Nothing new should be added
here: the shape it serves is frozen by what is already installed on somebody's
phone.
"""
from fastapi import APIRouter, Body, Depends, HTTPException, Query

from . import arr, artwork, config, feedback, held, jellyfin, listenarr, logs, taste
from . import wants as asks
from .api import OVER_LIMIT_REQUEST, caller
from .books import acquisition, search, series, shelves, wants

log = logs.get("compat.nextread")

#: The audiobook protocol version, frozen. It is what shipped, and the clients
#: that read it cannot be updated to read anything else.
LEGACY_PROTOCOL = 1

#: The name `/info` answers with under this prefix, which is the old service's
#: rather than this one's: clients and the same-origin check both compare it,
#: and answering `nextup` here would read as the wrong service on the route.
LEGACY_SERVICE = "nextread"

router = APIRouter(prefix="/nextread/api/v1")


@router.get("/info")
def info() -> dict:
    """That this service is here, answered without a token.

    It exists so absence and malfunction stop being the same answer. A client
    looks for this service at the Jellyfin origin, which most servers do not
    serve it from, so a 404 there has to mean "not installed" -- and it also
    means a missing proxy rule, a stopped container, a rejected token and a
    version this client cannot read, none of which the client can tell apart
    while every route needs credentials first.

    Deliberately says nothing about anybody, and deliberately does not list
    features: `/capabilities` negotiates those, per account, and a second list
    here would be one to keep in step for no gain.
    """
    return {"service": LEGACY_SERVICE, "protocol": LEGACY_PROTOCOL}


@router.get("/capabilities")
def capabilities(user: jellyfin.User = Depends(caller)) -> dict:
    """What this server supports, and what this account may do.

    Deliberately reports configured support rather than live reachability. A
    reachability probe would flap, would make a client's first screen wait on a
    downstream timeout, and still could not promise the next request will
    succeed -- so the POST stays authoritative about its own outcome.
    """
    remaining = wants.allowance(user)
    can_request = listenarr.configured()
    log.info("capabilities user=%s keyholder=%s remaining=%s",
             user.key, user.is_admin, remaining)
    return {
        "version": LEGACY_PROTOCOL,
        "user": {"id": user.id, "name": user.name, "keyholder": user.is_admin},
        "libraryIds": jellyfin.library_ids("book"),
        "playlistName": config.PLAYLIST_NAME,
        "want": {
            "supported": can_request,
            "dailyCap": wants.daily_cap(user),
            "remainingToday": remaining,
        },
        "states": [wants.ON_ITS_WAY, wants.STILL_LOOKING, wants.IN_LIBRARY],
        # Named blocks rather than a version bump: a client that predates either
        # route asks for neither, and one that postdates a server without them
        # hides its own control instead of failing a tap.
        "search": {"supported": can_request, "limit": config.SEARCH_LIMIT},
        "summary": {"supported": True},
        # `sampleUrl` on the summary. Its own block so a client knows an absent
        # address means "none published", not "this server never sends one".
        "sample": {"supported": True},
        "cancel": {"supported": can_request},
        "dismiss": {
            "supported": True,
            "undo": True,
            "days": config.DISMISS_TTL_DAYS,
        },
        "seriesWant": {"supported": can_request, "limit": config.SERIES_WANT_LIMIT},
        # Whether a series asked for whole is followed: books that come out in
        # it later are asked for by themselves. See `/api/v1/series/follows`.
        "seriesFollow": {"supported": can_request and config.FOLLOW_SERIES},
        # The same block as the main capabilities: whether a book asked for
        # past the day's allowance waits for a keyholder, for a client that
        # says `overLimit: "request"` on `/want` and `/series/want`.
        "approvals": held.capability(user),
        # Whether a book can be marked "more like this", "less like this" or
        # "already read" (POST /feedback here). Additive, like the two above.
        "feedback": {"supported": True},
    }


@router.get("/shelves")
def get_shelves(force: bool = False,
                held_asks: bool = Query(False, alias="held"),
                user: jellyfin.User = Depends(caller)) -> dict:
    """Both shelves, plus this account's outstanding requests and their state.

    ``owned`` carries Jellyfin item ids rather than rendered rows: the client
    hydrates them through its ordinary item request, so resume position,
    downloads and play-on-activation all keep working. Only the unowned half
    has to be described here, because it has no library item to describe.

    This read settles the Jellyfin playlist, which a GET was deliberately not
    doing before. In the audiobook service that write was owed to whoever
    loaded its shelf page, and this service does not have that page yet -- so
    with the read staying side-effect-free the playlist simply stopped being
    written, silently, leaving a stale list on every client that reaches the
    shelf through Jellyfin rather than through this API. The cost is one write
    per recomputation, not per request: a cached shelf carries whether its
    write is still outstanding, and settles it once.

    ``force`` recomputes instead of answering from the hour-long cache, and it
    is what a listener's pull to refresh asks for. Without it the shelf cannot
    be made to change at all inside that hour: a book finished a minute ago
    goes on being recommended, and the gesture reports success every time
    because the request it makes does succeed. It costs twelve seconds, which
    is why nothing takes this path on its own -- only somebody who has asked.

    An added query parameter rather than a new route, and that is consistent
    with the rule above: every build already installed sends no ``force``,
    takes the default, and gets the same bytes it gets today. The frozen thing
    is the shape of the answer, and that is untouched.
    """
    data = shelves.result(user, force=force, update_playlist=True)
    owned = shelves.owned_index(user)
    requests = wants.states(user.key, owned)
    # The first read after a restart can restore the shelf before its library
    # index exists. The arrival check above may have just obtained that index;
    # apply it to the same response so requests and suggestions agree.
    data = shelves.unowned_suggestions(data, owned)
    log.info("shelves served user=%s owned=%d suggestions=%d force=%s",
             user.key, len(data["own"]), len(data["discover"]), force)
    if held_asks:
        # Books waiting for a keyholder, and the ones a keyholder said no to,
        # for a client that asked for them; their states are the ones
        # `capabilities.approvals.states` names.
        requests = sorted(
            requests + [_held_request(row)
                        for row in asks.held_states(user, "book")],
            key=lambda row: row.get("requested_at") or 0, reverse=True)
    return {
        "version": LEGACY_PROTOCOL,
        "runId": data.get("run_id"),
        "rankerVersion": data.get("ranker_version"),
        "owned": [{
            "id": row["id"],
            "title": row["title"],
            "reason": row["why"],
            "recommendationId": row.get("recommendation_id"),
            "source": row.get("source"),
            # Additive: "more" on a book marked "more like this", absent
            # otherwise, which is all a build that predates marks ever sees.
            **({"opinion": row["opinion"]} if row.get("opinion") else {}),
        }
                  for row in data["own"]],
        "suggestions": [_suggestion(row) for row in data["discover"]],
        # The index rather than the shelf's own view of what is owned: a book
        # arrives under the ASIN the other marketplace issued for it, so
        # arrival is decided on title and author too.
        "requests": acquisition.enrich(requests),
    }


def _held_request(described: dict) -> dict:
    """A held book ask in this route's request shape: `asin`, not `itemKey`.

    A book series waiting as one ask carries its name where a book carries
    an ASIN, and `unit` says which.
    """
    out = {"asin": described["itemKey"], "title": described["title"],
           "requested_at": described["requestedAt"],
           "state": described["state"], "unit": described["unit"]}
    for key in ("imageUrl", "thumbnailUrl", "reason", "decidedBy",
                "decidedAt", "bookCount", "releasesOnItsOwn"):
        if key in described:
            out[key] = described[key]
    return out


@router.get("/search")
def get_search(q: str = "", kind: str = "book",
               user: jellyfin.User = Depends(caller)) -> dict:
    """Catalogue hits for a title, an author, or a whole series.

    Owned books are marked, not dropped: on the shelf an owned book is noise,
    but to somebody typing its title it is the answer.

    `kind` is two values and not three. A keyword search already matches an
    author -- "Brandon Sanderson" answers with his books, measured against the
    live catalogue -- so title and author are one search and offering them as
    two choices would be offering the same thing twice. A series is the one
    thing the keyword search genuinely cannot find, because a series is not a
    product in the catalogue and has to be resolved and then planned against
    the library.

    Defaults to books, so a client that predates this sends no `kind` and gets
    exactly what it got before.
    """
    if not q.strip():
        return {"version": LEGACY_PROTOCOL, "query": "", "kind": kind, "results": []}
    try:
        if kind == series.SERIES_KIND:
            results = series.search_rows(user, q)
        else:
            results = search.search(user, q)
    except arr.Unavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "version": LEGACY_PROTOCOL,
        "query": q.strip(),
        "kind": kind,
        "results": results,
    }


@router.get("/summary")
def get_summary(asin: str, user: jellyfin.User = Depends(caller)) -> dict:
    """One book's blurb, for a book that is not in the library to describe it.

    Its own request rather than a field on every row: a blurb is one Audible
    call per book, and a shelf or a search would pay for twenty-five of them to
    show text nobody has opened.
    """
    found = search.summary(asin)
    if not found["summary"]:
        # Not a 404: the book exists, the blurb does not, and a client that
        # cannot tell those apart shows the wrong message.
        log.info("summary empty asin=%s", asin)
    return {"version": LEGACY_PROTOCOL, **found}


@router.post("/want")
def post_want(user: jellyfin.User = Depends(caller),
              asin: str = Body(..., embed=True),
              title: str = Body("", embed=True),
              recommendation_id: str | None = Body(
                  None, embed=True, alias="recommendationId"),
              over_limit: str = Body("", embed=True, alias="overLimit")) -> dict:
    """Ask for one book. Repeating it is free and does not spend the allowance.

    `overLimit: "request"`: past the day's allowance, on a server that holds
    asks, it waits for a keyholder instead of being refused.
    """
    log.info("api want user=%s asin=%s", user.key, asin)
    try:
        state, message = wants.want(
            user, asin, title, recommendation_id,
            direct_book=True,
            over_limit=over_limit == OVER_LIMIT_REQUEST)
    except wants.Denied as denied:
        raise HTTPException(status_code=409, detail=str(denied)) from denied
    shelves.forget_asin(asin)
    return {"asin": asin, "state": state, "message": message,
            "remainingToday": wants.allowance(user)}


@router.post("/cancel")
def post_cancel(user: jellyfin.User = Depends(caller),
                asin: str = Body(..., embed=True)) -> dict:
    """Take one book off this account's list, and stop looking for it.

    Not a DELETE: the ASIN is the marketplace's, not this app's, and putting it
    in a path would need it escaped by every client that has one. It also does
    more than erase a row -- it calls an acquisition off -- and `cancel` says so
    where a method alone would not.
    """
    removed, message = wants.cancel(user, asin)
    if not removed:
        raise HTTPException(status_code=404, detail=message)
    return {"asin": asin, "removed": True, "message": message,
            "remainingToday": wants.allowance(user)}


@router.post("/dismiss")
def post_dismiss(user: jellyfin.User = Depends(caller),
                 asin: str = Body(..., embed=True),
                 recommendation_id: str | None = Body(
                     None, embed=True, alias="recommendationId")) -> dict:
    """Hide this book for the configured cooling-off period."""
    wants.dismiss(user, asin, recommendation_id)
    shelves.forget_asin(asin, user_key=user.key)
    shelves.expire(user.key)
    return {"asin": asin, "dismissed": True, "days": config.DISMISS_TTL_DAYS}


@router.post("/restore")
def post_restore(user: jellyfin.User = Depends(caller),
                 asin: str = Body(..., embed=True),
                 recommendation_id: str | None = Body(
                     None, embed=True, alias="recommendationId")) -> dict:
    """Undo a dismissal made by this account."""
    if not wants.restore(user, asin, recommendation_id):
        raise HTTPException(status_code=404, detail="That suggestion is not hidden.")
    shelves.expire(user.key)
    return {"asin": asin, "restored": True}


@router.post("/feedback")
def post_feedback(user: jellyfin.User = Depends(caller),
                  item_key: str = Body(..., embed=True, alias="itemKey"),
                  surface: str = Body(taste.OWNED, embed=True),
                  opinion: str = Body(taste.NO_OPINION, embed=True),
                  had: bool = Body(False, embed=True),
                  title: str = Body("", embed=True),
                  recommendation_id: str | None = Body(
                      None, embed=True, alias="recommendationId"),
                  if_revision: int | None = Body(
                      None, embed=True, alias="ifRevision")) -> dict:
    """Mark one book "more like this", "less like this" or "already read".

    The request API's `/feedback` for books, here because the book screen
    speaks this protocol and nothing else: `itemKey` is a library book's id
    ("owned") or a suggestion's ASIN ("catalogue"). Answers the state before
    as `previous`, which posted back is Undo.
    """
    try:
        return {"version": LEGACY_PROTOCOL,
                **feedback.take(user, "book", item_key, surface, opinion, had,
                                title, recommendation_id, if_revision)}
    except taste.Invalid as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except taste.Changed as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/series/want")
def post_series_want(user: jellyfin.User = Depends(caller),
                     name: str = Body(..., embed=True, alias="series"),
                     anchor_item_id: str | None = Body(
                         None, embed=True, alias="anchorItemId"),
                     over_limit: str = Body("", embed=True,
                                            alias="overLimit")) -> dict:
    """Ask for the books of one series the library does not hold yet.

    Decided against the library, not against Listenarr: whatever is already on
    the shelf under any edition is not asked for again. Bounded per tap and,
    for a capped account, per day; the sentence in the answer says what was
    asked for and what was not, because the screen that made the request has
    no row to show it on. See `series.want_series`.
    """
    log.info("api series want user=%s series=%r anchor=%s",
             user.key, name, anchor_item_id)
    try:
        outcome = series.want_series(
            user, name.strip(), anchor_item_id,
            over_limit=over_limit == OVER_LIMIT_REQUEST, follow=True)
    except series.NotASeries as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except series.Unresolvable as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except series.Unavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"version": LEGACY_PROTOCOL, **outcome,
            "remainingToday": wants.allowance(user)}


def _suggestion(row: dict) -> dict:
    """One unowned recommendation, as little of it as a client needs to show."""
    return {
        "asin": row.get("asin"),
        "title": row.get("title") or "",
        "authors": row.get("authors") or [],
        "narrators": row.get("narrators") or [],
        "series": row.get("series"),
        "seriesPosition": row.get("series_position"),
        "runtimeMinutes": row.get("runtime_min"),
        "description": row.get("description") or "",
        "reason": row.get("why") or [],
        "recommendationId": row.get("recommendation_id"),
        "source": row.get("source"),
        "state": "available",
        # Additive, as on the owned rows.
        **({"opinion": row["opinion"]} if row.get("opinion") else {}),
        # Additive: a build that predates covers ignores both names.
        **artwork.art(row.get("image")),
    }
