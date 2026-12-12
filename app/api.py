"""The JSON API, for clients that cannot sign in through a browser.

Everything here is reachable without the sign-in proxy in front of it, because
a native app has no way to complete an oauth2 flow. That makes this module the
only place in the service that authenticates a caller itself, and the only
place where getting authentication wrong exposes somebody else's list.

Two rules follow, and both are load-bearing:

* Identity comes from introspecting the caller's own Jellyfin access token,
  and a failure to introspect is a rejection. The browser resolver's fallback
  to `JELLYFIN_USER` must never be reachable from here.
* A GET does not acquire anything.
"""
import hashlib
import time

import httpx
from threading import Lock

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query

from . import (approvals, arr, config, describarr, feedback, gone, held,
               imports, jellyfin, logs, media, notices, playlists, podcasts,
               queue_details, recommendations, seasons, store, taste, wants)
from .books import acquisition

log = logs.get("api")

router = APIRouter(prefix="/api/v1")

# Introspection results, keyed by a digest of the token rather than the token.
# Short-lived on purpose: expiry is the only thing that makes a token revoked
# in Jellyfin stop working here.
_tokens: dict[str, tuple[float, jellyfin.User]] = {}
_tokens_guard = Lock()


def _cached_user(digest: str) -> jellyfin.User | None:
    with _tokens_guard:
        entry = _tokens.get(digest)
    if entry and time.monotonic() - entry[0] <= config.TOKEN_CACHE_SECONDS:
        return entry[1]
    return None


def caller(authorization: str | None = Header(default=None),
           x_emby_token: str | None = Header(default=None)) -> jellyfin.User:
    """The authenticated account behind this request.

    Accepts the token inside the usual Jellyfin handshake header --
    `MediaBrowser Token="...", Client="...", Device="..."` -- or as the
    `X-Emby-Token` some clients send instead. Never from the query string: a
    token in a URL ends up in access logs.
    """
    token = jellyfin.token_from_header(authorization) or (x_emby_token or "").strip()
    if not token:
        log.warning("api call with no access token")
        raise HTTPException(status_code=401, detail="No Jellyfin access token.")

    digest = hashlib.sha256(token.encode()).hexdigest()
    if (found := _cached_user(digest)) is not None:
        return found
    try:
        found = jellyfin.user_from_token(token)
    except jellyfin.TokenRejected as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except jellyfin.JellyfinUnavailable as exc:
        # Serving anything at all here would mean guessing at authorisation.
        raise HTTPException(
            status_code=503, detail="Jellyfin is unreachable.") from exc
    with _tokens_guard:
        # Expired entries go here rather than accumulating: the only thing that
        # ever reads one again is this same lookup, so nothing else would clear
        # a rotated token's row for the life of the process.
        cutoff = time.monotonic() - config.TOKEN_CACHE_SECONDS
        for stale in [k for k, (at, _) in _tokens.items() if at <= cutoff]:
            del _tokens[stale]
        _tokens[digest] = (time.monotonic(), found)
    return found


@router.get("/info")
def info() -> dict:
    """That this service is here, answered without a token.

    It exists so absence and malfunction stop being the same answer. A client
    looks for this service at the Jellyfin origin, which most servers do not
    serve it from, so a 404 there has to mean "not installed" -- and it also
    means a missing proxy rule, a stopped container, a rejected token and a
    version the client cannot read, none of which the client can tell apart
    while every route asks for credentials first.

    Deliberately says nothing about anybody, and deliberately does not list
    media: `/capabilities` settles those per account, and a second list here
    would be one more to keep in step for no gain.
    """
    return {"service": config.SERVICE_NAME,
            "protocol": config.API_VERSION,
            # Additive. A shipped client reads `protocol`, ignores unknown
            # keys, and goes on speaking 1; a newer one sees that 2 is
            # available and asks for it. See `capabilities`.
            "protocols": list(SUPPORTED_PROTOCOLS)}


#: Every shape this server can answer in. 1 is what shipped: films, series and
#: music. 2 adds books. 3 adds podcasts' recommendations, with a second surface
#: a shipped client does not know (what the library could add). Podcasts are
#: never asked for here: they are added through Jellyfin (2026-10-27).
SUPPORTED_PROTOCOLS = (1, 2, 3)

#: Media a protocol-1 client is told about. Books are withheld deliberately,
#: and not because a fourth medium would fail to decode -- it decodes fine. A
#: books library named for requests here, while the audiobook protocol also
#: names it for recommendations, makes a shipped client draw two rows for the
#: one feature from the one server. The merge exists to stop that, not to ship
#: it to builds already in the field.
PROTOCOL_1_MEDIA = ("movie", "series", "music")

#: Media a protocol-2 client is told about: everything but podcasts.
PROTOCOL_2_MEDIA = ("movie", "series", "music", "book")


@router.get("/capabilities")
def capabilities(protocol: int = 1,
                 user: jellyfin.User = Depends(caller)) -> dict:
    """What this server serves, and what this account may ask for.

    Reports configured support rather than live reachability. A probe would
    flap, would put a downstream timeout in front of a client's first screen,
    and still could not promise the next request will succeed -- so the POST
    stays authoritative about its own outcome.

    `media` is the whole extension point. A client shows a control for a
    medium listed here and shows nothing at all for one that is absent, which
    is how a deployment with only Radarr in it says "films, and nothing else"
    without the client knowing anything about acquisition tools.
    """
    if protocol not in SUPPORTED_PROTOCOLS:
        # Refused rather than served the nearest shape. A client asking for a
        # protocol this server does not have is either newer than the server
        # or has a typo, and quietly handing it the legacy answer would make
        # both of those look like a server that simply has fewer media.
        raise HTTPException(
            status_code=400,
            detail=f"This server speaks protocol "
                   f"{', '.join(str(v) for v in SUPPORTED_PROTOCOLS)}, "
                   f"not {protocol}.")
    offered = media.available()
    if protocol == 1:
        offered = {key: value for key, value in offered.items()
                   if key in PROTOCOL_1_MEDIA}
    elif protocol == 2:
        offered = {key: value for key, value in offered.items()
                   if key in PROTOCOL_2_MEDIA}
    blocks = []
    for found in offered.values():
        blocks.append({
            "medium": found.key,
            "label": found.label,
            "libraryIds": list(found.library_ids),
            "units": list(found.units),
            "unitCosts": {unit: media.cost(found.key, unit)
                          for unit in found.units},
            "dailyCap": wants.daily_cap(user, found.key),
            "remainingToday": wants.allowance(user, found.key),
            # Whether the tool that acquires this medium answered when it was
            # last asked. Published because a client had no way to tell "no
            # matches" from "Radarr did not answer", and the medium is
            # deliberately still offered while a backend is down -- so without
            # this the outage is invisible on every surface.
            "backendReachable": found.backend_reachable,
            "backendDetail": found.backend_detail,
        })
        if found.key == media.SERIES:
            # Which seasons an ask gets. `choice` is null until this account
            # has chosen, and `default` is null while the server gives nobody
            # one -- both null is a client's cue to ask before the first
            # series. Additive, so an older client ignores it.
            blocks[-1]["seasons"] = _seasons_block(user)
    log.info("capabilities user=%s keyholder=%s media=%s",
             user.key, user.is_admin, [b["medium"] for b in blocks])
    recommendation_media = []
    for medium_key in recommendations.SUPPORTED_MEDIA:
        if medium_key == media.PODCAST and protocol < 3:
            # A shipped client draws every listed medium's owned shelf and
            # knows nothing of a catalogue surface; podcasts wait for a client
            # that asked for them.
            continue
        try:
            recommendation_libraries = list(
                recommendations.library_ids(medium_key))
        except jellyfin.JellyfinUnavailable:
            # Capabilities are discovery, not the recommendation request
            # itself. One temporary library failure must not make request
            # support or the other recommendation medium vanish.
            continue
        if recommendation_libraries:
            recommendation_media.append({
                "medium": medium_key,
                "libraryIds": recommendation_libraries,
                # Podcasts have a second shelf, of what the library does not
                # hold, because there is a catalogue to draw one from, and a
                # listener adds what they take from it through Jellyfin.
                # Films and shows keep one until they have the same.
                "surfaces": (["owned", "catalogue"]
                             if medium_key == media.PODCAST else ["owned"]),
                "limit": recommendations.limit(medium_key),
            })
    return {
        "version": config.API_VERSION,
        "service": "nextup",
        "user": {"id": user.id, "name": user.name, "keyholder": user.is_admin},
        "media": blocks,
        "states": [wants.ON_ITS_WAY, wants.STILL_LOOKING, wants.IN_LIBRARY],
        "search": {"supported": True, "limit": config.SEARCH_LIMIT},
        "cancel": {"supported": True},
        # Absent on a server with no describarr configured, and a client shows
        # nothing at all for it then -- the same rule `media` follows, and the
        # same reason it is reported from configuration rather than from a
        # probe. Additive, so a client that predates it goes on working.
        "describe": {"supported": describarr.configured(),
                     # Whether GET /describe/{itemId} can say what became of
                     # a request. Additive, so an older client ignores it.
                     "status": describarr.configured()},
        # Whether this server will clear an acquisition tool's row when
        # something is deleted from the library. Additive, and reported from
        # configuration for the same reason `describe` is: a deployment with
        # no acquisition tool at all has nothing to clear, and a client told
        # false says nothing about it rather than offering a no-op.
        "deleted": {"supported": gone.supported()},
        # Whether a whole list can be handed over at once. Additive, and true
        # wherever anything at all can be asked for -- importing needs
        # somewhere to send a request and nothing else.
        #
        # `importList` rather than `import`, which is a keyword in Python and
        # in Swift both: a JSON key that cannot be spelled as a field name is
        # an irritation in every client that reads it.
        #
        # `maxRows` is the limit for anything but music, kept for clients
        # that read one number; `maxRowsByMedium` has each. `queue` is music
        # past the day's import allowance waiting for a later day rather than
        # being refused, readable and stoppable at /import/queue.
        # `automatic`: exact matches are asked for as a list is looked up,
        # and only near misses are left for a person to confirm.
        "importList": {"supported": bool(offered),
                       "automatic": True,
                       # A list of songs can be given a playlist name: the
                       # songs go into that playlist of the caller's.
                       "playlist": media.MUSIC in offered,
                       "maxRows": config.IMPORT_MAX_ROWS,
                       "maxRowsByMedium": {key: imports.max_rows(key)
                                           for key in offered},
                       "queue": {"supported": media.MUSIC in offered,
                                 "songsPerDay": config.IMPORT_MUSIC_DAILY_SONGS}},
        "recommendations": {
            "media": recommendation_media,
        },
        # Whether an ask past the day's allowance waits for a keyholder rather
        # than being refused, for a client that says it can show that (see
        # `/want`'s `overLimit`). Additive: a client that predates it never
        # says so, and is refused at the limit as before.
        "approvals": held.capability(user),
        # Whether asking for a whole book series follows it, so books that
        # come out in it later are asked for by themselves. Additive.
        "seriesFollow": {"supported": config.FOLLOW_SERIES
                         and media.get(media.BOOK) is not None},
        # Whether this account can be told on its phone what happens to its
        # requests, and whether it asked to be. Additive.
        "requestNotices": notices.capability(user),
        # Whether a suggestion can be marked "more like this", "less like
        # this" or "already had it" (POST /feedback). Additive: a client that
        # predates it offers none of the three, and a recommendation row
        # carries `opinion` only when it has one.
        #
        # `list`: GET /feedback answers every mark an account has made in a
        # medium, so a client can say "liked it" beside a book in its own
        # library lists, where no suggestion row carries it. `manyLimit`: how
        # many marks one POST /feedback/many may carry, as when a whole series
        # is answered at once. Both additive.
        "feedback": {"supported": True, "list": True,
                     "manyLimit": feedback.MANY_LIMIT},
    }


@router.post("/feedback")
def post_feedback(user: jellyfin.User = Depends(caller),
                  medium: str = Body(..., embed=True),
                  item_key: str = Body(..., embed=True, alias="itemKey"),
                  surface: str = Body(taste.OWNED, embed=True),
                  opinion: str = Body(taste.NO_OPINION, embed=True),
                  had: bool = Body(False, embed=True),
                  title: str = Body("", embed=True),
                  recommendation_id: str | None = Body(
                      None, embed=True, alias="recommendationId"),
                  if_revision: int | None = Body(
                      None, embed=True, alias="ifRevision")) -> dict:
    """Say "more like this", "less like this" or "already had it" about one suggestion.

    `itemKey` is the id the suggestion came with: a Jellyfin item id on a
    shelf of what the library holds (`surface` "owned"), a catalogue key on a
    shelf of what it does not ("catalogue": an ASIN for a book, a podcast's
    item key). `opinion` is "more", "less" or "" and `had` says whether it has
    already been watched, read or heard. Both empty takes the mark back.

    The answer carries the state before as `previous`: posting that back, with
    `ifRevision` set to the `revision` this answer gave, is Undo, and a mark
    changed since somewhere else is left alone (409). The shelves a mark
    changes are rebuilt behind the answer; what was just hidden is already
    gone from the next read of any of them.
    """
    try:
        return feedback.take(user, medium, item_key, surface, opinion, had,
                             title, recommendation_id, if_revision)
    except taste.Invalid as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except taste.Changed as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/feedback")
def get_feedback(medium: str,
                 user: jellyfin.User = Depends(caller)) -> dict:
    """Every mark this account has made in one medium that still says something.

    For a client's own lists, where no suggestion row carries `opinion`: a
    book in the library said "liked it" about, or "less like this". Each row
    is `itemKey`, `surface`, `opinion` ("" for none), `had` and `revision`,
    and a book's `asin` where one is known; `revision` at the top is the
    newest change, taken back ones included.
    """
    try:
        return {"version": config.API_VERSION, **feedback.answers(user, medium)}
    except taste.Invalid as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/feedback/many")
def post_feedback_many(user: jellyfin.User = Depends(caller),
                       medium: str = Body(..., embed=True),
                       marks: list = Body(..., embed=True)) -> dict:
    """Several marks at once, as when a whole book series is answered from the library.

    Each of `marks` is what POST /feedback takes, less `medium`:
    `itemKey`, `surface`, `opinion`, `had`, and optionally `title` and
    `ifRevision`. All are checked before any is written (400 for the lot when
    one is wrong); one sent with `ifRevision` and changed since elsewhere is
    left alone and answered `changed: true` while the rest go through. The
    answers come back as `marks`, in the order sent, each as POST /feedback
    answers. One rebuild follows, behind the answer.
    """
    try:
        answered = feedback.take_many(user, medium, marks)
    except taste.Invalid as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"version": config.API_VERSION, "medium": medium, "marks": answered}


@router.put("/request-notices")
def put_request_notices(user: jellyfin.User = Depends(caller),
                        on: bool = Body(..., embed=True)) -> dict:
    """Turn this account's request notices on or off. 409 where the server cannot send them."""
    if not notices.supported():
        raise HTTPException(
            status_code=409,
            detail="This server cannot put notices on phones.")
    notices.set_wanted(user.key, on)
    log.info("request notices user=%s on=%s", user.key, on)
    return notices.capability(user)


@router.get("/series/follows")
def get_follows(user: jellyfin.User = Depends(caller)) -> dict:
    """The book series this account follows, the earliest followed first."""
    return {"version": config.API_VERSION,
            "follows": [{"series": row["series"],
                         "title": row["title"] or row["series"],
                         "anchorItemId": row["anchor_item_id"] or None,
                         "followedAt": row["followed_at"],
                         "checkedAt": row["checked_at"]}
                        for row in store.followed(user.key)]}


@router.post("/series/unfollow")
def post_unfollow(user: jellyfin.User = Depends(caller),
                  name: str = Body(..., embed=True, alias="series")) -> dict:
    """Stop following one book series. 404 when this account did not follow it."""
    if not store.unfollow_series(user.key, name.strip()):
        raise HTTPException(status_code=404,
                            detail=f"You are not following {name.strip()}.")
    log.info("series unfollowed user=%s series=%r", user.key, name.strip())
    return {"series": name.strip(), "following": False}


@router.get("/search")
def get_search(medium: str, q: str = "", unit: str = "",
               user: jellyfin.User = Depends(caller)) -> dict:
    """Catalogue hits for something the caller already has in mind.

    Things the library already holds are marked, not dropped: to somebody
    typing a title, the copy they own is the answer, and hiding it reads as
    the search being broken.
    """
    if media.get(medium) is None:
        raise HTTPException(
            status_code=404, detail=f"This server does not serve {medium}.")
    query = q.strip()
    try:
        results = wants.search(query, medium, unit, user) if query else []
    except jellyfin.JellyfinUnavailable as exc:
        # 503 in JSON, like the recommendation route. The application's own
        # handler renders an HTML page, which is right for the browser pages
        # and useless to a client that asked for JSON.
        raise HTTPException(
            status_code=503,
            detail="Jellyfin could not be reached, so what the library "
                   "already holds is not known.") from exc
    except arr.Unavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    log.info("search user=%s medium=%s unit=%s q=%r hits=%d",
             user.key, medium, unit or "-", query, len(results))
    return {"version": config.API_VERSION, "medium": medium,
            "unit": unit, "query": query, "results": results}


@router.get("/requests")
def get_requests(medium: str | None = None, held_asks: bool = Query(
                     False, alias="held"),
                 user: jellyfin.User = Depends(caller)) -> dict:
    """This account's requests and what has become of each.

    `held=true` adds the asks waiting for a keyholder and the ones a keyholder
    said no to, in states `capabilities.approvals.states` names. Without it
    the list is what it always was, for a client that knows three states.
    """
    try:
        rows = wants.states(user, medium, include_held=held_asks)
    except jellyfin.JellyfinUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail="Jellyfin could not be reached, so whether these have "
                   "arrived is not known.") from exc
    return {
        "version": config.API_VERSION,
        "requests": queue_details.enrich(acquisition.enrich(rows, key="itemKey")),
        "remainingToday": {found.key: wants.allowance(user, found.key)
                           for found in media.available().values()},
    }


@router.get("/recommendations")
def get_recommendations(
    medium: str,
    library_id: str = Query(default="", alias="libraryId"),
    refresh: bool = Query(default=False),
    surface: str = Query(default="owned"),
    user: jellyfin.User = Depends(caller),
) -> dict:
    """Recommendations for one medium and one authenticated account.

    `surface` is `owned` (what the library holds and this account has not
    started) or, for podcasts, `catalogue`: podcasts the library does not
    hold, near what this account listens to, each one a show a listener adds
    through Jellyfin.
    """
    if medium not in recommendations.SUPPORTED_MEDIA:
        raise HTTPException(
            status_code=404,
            detail=f"This server does not recommend {medium} yet.")
    if surface == "catalogue":
        if medium != media.PODCAST:
            raise HTTPException(
                status_code=404,
                detail=f"This server has no catalogue shelf for {medium}.")
        try:
            rows = podcasts.catalogue_shelf(user, force=refresh)
        except jellyfin.JellyfinUnavailable as exc:
            raise HTTPException(
                status_code=503, detail="Jellyfin is unreachable.") from exc
        return {"version": config.API_VERSION, "medium": medium,
                "surface": surface, "recommendations": rows}
    if surface != "owned":
        raise HTTPException(status_code=404,
                            detail=f"No such shelf: {surface}.")
    try:
        shelf = recommendations.result(
            user, library_id, force=refresh, medium=medium)
    except recommendations.UnknownLibrary as exc:
        raise HTTPException(
            status_code=404,
            detail="This server does not recommend that library.") from exc
    except jellyfin.JellyfinUnavailable as exc:
        raise HTTPException(
            status_code=503,
            detail="Jellyfin is unreachable.") from exc
    return {
        "version": config.API_VERSION,
        "medium": medium,
        "libraryId": library_id,
        "rankerVersion": shelf["ranker_version"],
        "seedCount": shelf["seed_count"],
        "recommendations": shelf["recommendations"],
    }


@router.post("/want")
def post_want(user: jellyfin.User = Depends(caller),
              medium: str = Body(..., embed=True),
              item_key: str = Body(..., embed=True, alias="itemKey"),
              unit: str = Body("", embed=True),
              title: str = Body("", embed=True),
              year: str = Body("", embed=True),
              artist: str = Body("", embed=True),
              source: str = Body("", embed=True),
              ref: str = Body("", embed=True),
              album: str = Body("", embed=True),
              duration_seconds: float | None = Body(
                  None, embed=True, alias="durationSeconds"),
              seasons_asked: dict | None = Body(
                  None, embed=True, alias="seasons"),
              remember: bool = Body(False, embed=True),
              image_url: str | None = Body(None, embed=True, alias="imageUrl"),
              overview: str | None = Body(None, embed=True),
              over_limit: str = Body("", embed=True, alias="overLimit")) -> dict:
    """Ask for one thing. Repeating it is free and spends no allowance.

    `overLimit: "request"` is a client that can show a waiting request: past
    the day's allowance, on a server that holds asks, this one waits for a
    keyholder (state `waiting_for_approval`) instead of being refused.

    `seasons` (series only) is which of them to ask for this once, as in
    `/capabilities`; absent, the account's usual choice applies. `remember`
    also keeps it as that usual choice.

    The extra fields are what the search hit said. Films and series need none
    of them -- their ledger key carries the provider id and the acquisition
    tool looks the rest up itself -- but music has no such id, so the credit
    and the catalogue reference have to travel with the request.

    `album` and `durationSeconds` are what the search result already published
    and this route used to drop. Duration is the one that matters: buskarr's
    matcher treats an unknown duration as "cannot judge" and lets any length
    through, so a request that forgets a thirty-second track is thirty seconds
    long will accept a two-second file of the same name. Both are optional --
    a client that does not send them is no worse off than before.

    `imageUrl` and `overview` are the hit's picture and blurb, kept on the
    request so the list of requests can show them. Radarr's and Sonarr's own
    answers are preferred where there are any; music has nothing else.

    A podcast is never asked for here: it is added through Jellyfin, and this
    answers it as any medium the server does not offer.
    """
    log.info("api want user=%s medium=%s key=%s", user.key, medium, item_key)
    choice = None
    if seasons_asked is not None and medium == media.SERIES:
        try:
            choice = seasons.from_body(seasons_asked)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    hit = {"title": title, "year": year, "artist": artist,
           "source": source, "ref": ref, "album": album,
           "durationSeconds": duration_seconds,
           "imageUrl": image_url or "", "overview": overview or ""}
    try:
        state, message = wants.want(user, medium, item_key, unit, hit,
                                    choice=choice, remember=remember,
                                    direct_book=medium == media.BOOK and unit in ("", "book"),
                                    over_limit=over_limit == OVER_LIMIT_REQUEST)
    except wants.Denied as denied:
        raise HTTPException(status_code=409, detail=str(denied)) from denied
    except (arr.Unavailable, jellyfin.JellyfinUnavailable) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"medium": medium, "itemKey": item_key, "state": state,
            "message": message,
            "remainingToday": wants.allowance(user, medium)}


@router.post("/describe")
def post_describe(user: jellyfin.User = Depends(caller),
                  item_id: str = Body(..., embed=True, alias="itemId")) -> dict:
    """Queue one film, series or season to have audio description added.

    Not an allowance question and not written to the ledger. Nothing is
    acquired and nobody's line is used: the file is already here, and this asks
    for a track to be built against it from a source describarr already
    searches. Repeating it is harmless -- describarr's own ledger skips what it
    has finished -- so there is nothing to spend and nothing to refuse.

    The path comes from this service because `Path` is administrator-only in
    Jellyfin, and a listener's client cannot see it.

    Where this server sends notices, who asked for a film is remembered once
    describarr has taken it, so they can be told when its description is
    ready (`notices.asked_for_description`).
    """
    if not describarr.configured():
        raise HTTPException(
            status_code=503,
            detail="This server has no describarr configured.")
    item = jellyfin.item_with_path(item_id, user.id)
    if item is None:
        raise HTTPException(status_code=404, detail="No such item.")
    kind = item.get("Type", "")
    if kind not in describarr.DESCRIBABLE_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Audio description cannot be requested for {(kind or 'these').lower()} items. "
                   "Ask for a film, a series or a season.")
    if not (item.get("Path") or "").strip():
        # A title Jellyfin knows about but cannot place on disk -- a stale
        # entry, or a library this container does not mount. Said plainly
        # rather than passed on, because describarr would answer 400 about a
        # path the listener never supplied.
        raise HTTPException(
            status_code=404,
            detail=f"{item.get('Name', 'That')} has no file on the server.")
    log.info("api describe user=%s type=%s id=%s", user.key, kind, item_id)
    try:
        detail = describarr.request(item)
    except describarr.DescribeRefused as refused:
        # 409 rather than a 5xx. describarr answering "no source has a
        # description for this" is the ordinary outcome for a film nothing has
        # described, not an outage, and its own sentence is better than one
        # invented here. A client that reads 5xx as "the server is down" would
        # both hide that sentence and blame the wrong thing.
        raise HTTPException(
            status_code=409,
            detail=refused.detail or "describarr would not take the request.")
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=503,
            detail=f"describarr could not be reached: {exc}")
    notices.asked_for_description(user.key, item_id, item)
    return {"queued": True, "detail": detail}


@router.get("/describe/{item_id}")
def get_describe(item_id: str,
                 user: jellyfin.User = Depends(caller)) -> dict:
    """What became of asking for this title's audio description.

    A request used to end at "it will appear when it is ready", and when no
    source had a description it never appeared and nothing said so: a listener
    asked for Heat's described track twice, five days apart (EchoFin audit
    2026-09-23, feature 5). describarr keeps the latest outcome per file; this
    asks it, with the path a listener's client cannot see.

    A film and an episode each have one answer. A series or a season is a
    folder of episodes with an answer apiece, so it is answered "unknown"
    rather than summed into one that would be wrong for most of them.
    """
    if not describarr.configured():
        raise HTTPException(
            status_code=503,
            detail="This server has no describarr configured.")
    item = jellyfin.item_with_path(item_id, user.id)
    if item is None:
        raise HTTPException(status_code=404, detail="No such item.")
    base = {"version": config.API_VERSION, "itemId": item_id}
    if (item.get("Type") not in describarr.OUTCOME_TYPES
            or not (item.get("Path") or "").strip()):
        return {**base, "state": "unknown", "detail": "", "at": ""}
    try:
        found = describarr.outcome(item)
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=503,
            detail="The description service could not be reached, so what "
                   "became of this title is not known.") from exc
    log.info("api describe status user=%s id=%s state=%s",
             user.key, item_id, found["state"])
    return {**base, **found}


@router.post("/allowance/reset")
def post_allowance_reset(
        caller_user: jellyfin.User = Depends(caller),
        account: str = Body(..., embed=True),
        medium: str = Body("", embed=True)) -> dict:
    """Give one account its day's requests back. Administrators only.

    `medium` empty means every medium this server serves, which is what
    somebody who has been told "I have run out" almost always means; naming
    one is for giving back the books without also giving back the films.

    Not a reset of anything stored against the requests themselves. The ledger
    keeps saying when each thing was asked for, and a marker records that the
    day was forgiven -- so the list a person sees, and the order it is in, are
    the same either side of this call.
    """
    if not caller_user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="Giving an account its requests back needs a Jellyfin "
                   "administrator account.")
    try:
        target = jellyfin.account(account)
    except LookupError as unknown:
        raise HTTPException(status_code=404, detail=str(unknown)) from unknown

    wanted = [medium] if medium else list(media.available())
    reset = []
    for each in wanted:
        try:
            remaining = wants.reset_allowance(target, each)
        except LookupError as unserved:
            raise HTTPException(status_code=404,
                                detail=str(unserved)) from unserved
        reset.append({"medium": each, "remainingToday": remaining})

    log.info("allowance reset by=%s for=%s media=%s",
             caller_user.key, target.key, [r["medium"] for r in reset])
    return {"account": {"id": target.id, "name": target.name,
                        "keyholder": target.is_admin},
            "reset": reset}


@router.post("/allowance/cap")
def post_allowance_cap(
        caller_user: jellyfin.User = Depends(caller),
        account: str = Body(..., embed=True),
        medium: str = Body("", embed=True),
        daily_cap: int | None = Body(None, embed=True, alias="dailyCap")
) -> dict:
    """Give one account its own daily allowance. Administrators only.

    `dailyCap` null puts the account back on the configured cap, which is not
    the same as setting it to that number: the default moves when the setting
    does, and a copy of today's value does not.

    `medium` empty means every medium this server serves. An administrator's
    own allowance is stored all the same and simply not consulted while they
    remain one -- refusing to store it would mean a demoted account silently
    inheriting the default instead of what somebody chose for it.
    """
    if not caller_user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="Setting an account's allowance needs a Jellyfin "
                   "administrator account.")
    try:
        target = jellyfin.account(account)
    except LookupError as unknown:
        raise HTTPException(status_code=404, detail=str(unknown)) from unknown

    served = list(media.available())
    wanted = [medium] if medium else served
    for each in wanted:
        if each not in served:
            raise HTTPException(status_code=404,
                                detail=f"this server does not serve {each!r}")
    try:
        for each in wanted:
            if daily_cap is None:
                store.clear_cap(target.key, each)
            else:
                store.set_cap(target.key, each, daily_cap)
    except ValueError as refused:
        raise HTTPException(status_code=422, detail=str(refused)) from refused

    log.info("allowance cap by=%s for=%s media=%s cap=%s",
             caller_user.key, target.key, wanted,
             "default" if daily_cap is None else daily_cap)
    return {"account": {"id": target.id, "name": target.name,
                        "keyholder": target.is_admin},
            "allowances": [{"medium": each,
                            "dailyCap": wants.daily_cap(target, each),
                            "ownCap": store.cap_override(target.key, each),
                            "remainingToday": wants.allowance(target, each)}
                           for each in wanted]}


@router.get("/allowance")
def get_allowance(caller_user: jellyfin.User = Depends(caller),
                  account: str = "") -> dict:
    """What one account is allowed and has left, per medium.

    Its own account for anybody; another's for an administrator. Asking about
    somebody else is how the page that sets these draws what is there now,
    and reading one's own is what makes this useful to a client that wants the
    figures without the rest of `capabilities`.
    """
    target = caller_user
    if account:
        if not caller_user.is_admin:
            raise HTTPException(
                status_code=403,
                detail="Reading another account's allowance needs a Jellyfin "
                       "administrator account.")
        try:
            target = jellyfin.account(account)
        except LookupError as unknown:
            raise HTTPException(status_code=404,
                                detail=str(unknown)) from unknown
    return {"account": {"id": target.id, "name": target.name,
                        "keyholder": target.is_admin},
            "allowances": [{"medium": key,
                            "dailyCap": wants.daily_cap(target, key),
                            "ownCap": store.cap_override(target.key, key),
                            "remainingToday": wants.allowance(target, key)}
                           for key in sorted(media.available())]}


@router.post("/deleted")
def post_deleted(user: jellyfin.User = Depends(caller),
                 item_id: str = Body("", embed=True, alias="itemId"),
                 kind: str = Body("", embed=True, alias="type"),
                 name: str = Body("", embed=True),
                 provider_ids: dict | None = Body(None, embed=True,
                                                  alias="providerIds"),
                 authors: list | None = Body(None, embed=True)) -> dict:
    """Something has been deleted from the library; clear what still points at it.

    A report of a fact rather than an instruction, which is why it is named
    for what happened rather than for what to do about it: the client knows a
    file has gone and nothing else, and what that means -- a Radarr row to
    remove, a Listenarr row to drop, a ledger entry to sweep, or nothing at
    all -- is this service's to decide.

    Not a DELETE on anything. The Jellyfin id it carries has already stopped
    naming a resource, and the thing being changed is a row in a different
    tool entirely.

    Every caller is checked against the library rather than believed: see
    `gone`, which re-reads Jellyfin for the provider id before it touches
    anything.
    """
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Only a server administrator can clear household acquisitions.")
    item = {"itemId": item_id, "type": kind, "name": name,
            "providerIds": provider_ids or {},
            "authors": [a for a in (authors or []) if isinstance(a, str)]}
    try:
        report = gone.clear(item)
    except gone.StillHere as exc:
        # 409 rather than 400: nothing about the request was malformed, the
        # world simply is not in the state it described. The sentence is the
        # server's own and is worth repeating to whoever pressed delete.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except gone.Unsettled as exc:
        log.warning("deleted user=%s id=%s unsettled: %s", user.key, item_id, exc)
        raise HTTPException(
            status_code=503,
            detail="The library could not be checked, so nothing was changed."
        ) from exc
    log.info("deleted user=%s id=%s type=%s cleared=%s",
             user.key, item_id, kind, report["cleared"])
    return report


@router.put("/seasons")
def put_seasons(user: jellyfin.User = Depends(caller),
                choice: str | None = Body(None, embed=True),
                first: int | None = Body(None, embed=True, alias="from"),
                last: int | None = Body(None, embed=True, alias="to")) -> dict:
    """Set which seasons of a series this account usually asks for.

    The same shape `/capabilities` publishes, and a null `choice` clears it
    back to not chosen. Kept here rather than on the phone so the count of who
    chose what is somewhere a keyholder can read it, and so a second device or
    a reinstall does not ask again.
    """
    if media.get(media.SERIES) is None:
        raise HTTPException(status_code=409,
                            detail="Series are not available on this server.")
    if choice is None:
        store.put_user_setting(user.key, seasons.SETTING, "")
        log.info("seasons cleared user=%s", user.key)
        return _seasons_block(user)
    try:
        picked = seasons.from_body({"choice": choice, "from": first, "to": last})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    store.put_user_setting(user.key, seasons.SETTING, picked.encode())
    log.info("seasons set user=%s choice=%s", user.key, picked.encode())
    return _seasons_block(user)


def _seasons_block(user: jellyfin.User) -> dict:
    own = seasons.decode(store.user_setting(user.key, seasons.SETTING))
    default = seasons.decode(config.SERIES_SEASONS_DEFAULT)
    return {"choices": list(seasons.CHOICES),
            "choice": own.as_json() if own else None,
            "default": default.as_json() if default else None}


#: What a client sends as `overLimit` to have an ask past the allowance wait
#: for a keyholder. A word rather than a boolean, so a later client can ask
#: for something else past the limit without a second field.
OVER_LIMIT_REQUEST = "request"


def _keyholder(user: jellyfin.User) -> None:
    if not user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="Approving requests needs a Jellyfin administrator account.")


@router.get("/approvals")
def get_approvals(user: jellyfin.User = Depends(caller)) -> dict:
    """Everything waiting for a keyholder, the longest waiting first."""
    _keyholder(user)
    return {"version": config.API_VERSION, "approvals": approvals.waiting()}


@router.post("/approvals/approve")
def post_approve(user: jellyfin.User = Depends(caller),
                 medium: str = Body(..., embed=True),
                 item_key: str = Body(..., embed=True, alias="itemKey"),
                 seasons_asked: dict | None = Body(
                     None, embed=True, alias="seasons")) -> dict:
    """Say yes to one waiting thing, for everybody who asked for it.

    `seasons` (series only) replaces the seasons it was asked for with, in
    `/want`'s form. 409 when the acquisition tool refuses it, and it goes on
    waiting; 404 when nothing is waiting under that key any more.
    """
    _keyholder(user)
    choice = None
    if seasons_asked is not None and medium == media.SERIES:
        try:
            choice = seasons.from_body(seasons_asked)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        return approvals.approve(user, medium, item_key, choice)
    except approvals.NothingWaiting as gone_already:
        raise HTTPException(status_code=404,
                            detail=str(gone_already)) from gone_already
    except wants.Denied as denied:
        raise HTTPException(status_code=409, detail=str(denied)) from denied
    except (arr.Unavailable, jellyfin.JellyfinUnavailable) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/approvals/decline")
def post_decline(user: jellyfin.User = Depends(caller),
                 medium: str = Body(..., embed=True),
                 item_key: str = Body(..., embed=True, alias="itemKey"),
                 reason: str = Body("", embed=True)) -> dict:
    """Say no to one waiting thing, for everybody who asked for it.

    `reason` is optional, and shown to them on their list with the no.
    """
    _keyholder(user)
    try:
        return approvals.decline(user, medium, item_key, reason)
    except approvals.NothingWaiting as gone_already:
        raise HTTPException(status_code=404,
                            detail=str(gone_already)) from gone_already


@router.post("/cancel")
def post_cancel(user: jellyfin.User = Depends(caller),
                medium: str = Body(..., embed=True),
                item_key: str = Body(..., embed=True, alias="itemKey")) -> dict:
    """Take one thing off this account's list, and stop looking for it.

    Not a DELETE: the identifier belongs to a catalogue rather than to this
    service, and it does more than erase a row -- it calls an acquisition off,
    which `cancel` says and a method alone does not.
    """
    removed, message = wants.cancel(user, medium, item_key)
    if not removed:
        raise HTTPException(status_code=404, detail=message)
    return {"medium": medium, "itemKey": item_key, "removed": True,
            "message": message,
            "remainingToday": wants.allowance(user, medium)}


@router.post("/import")
def post_import(user: jellyfin.User = Depends(caller),
                medium: str = Body(..., embed=True),
                text: str = Body(..., embed=True),
                unit: str = Body("", embed=True),
                filename: str = Body("", embed=True),
                playlist: str = Body("", embed=True)) -> dict:
    """Read a list somebody has, and start matching it against the catalogue.

    The whole file as text, not rows a client has parsed. A native app that
    lets somebody pick a CSV out of their documents has the bytes in its hand
    and nothing to gain from implementing comma quoting, byte-order marks and
    delimiter sniffing a second time in another language -- and two parsers
    disagreeing about one file is a bug nobody can reproduce.

    Nothing is acquired here. This answers with what each row matched, and a
    second call confirms the ones a person has chosen. See `app/imports.py`.
    """
    try:
        import_id = imports.start(user, medium, unit, filename, text,
                                  playlist=playlist)
    except imports.Unreadable as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    log.info("api import %s user=%s medium=%s", import_id, user.key, medium)
    return _import_state(user, import_id)


# These two come before /import/{import_id}, which would otherwise take
# "queue" for a list id.
@router.get("/import/queue")
def get_import_queue(user: jellyfin.User = Depends(caller)) -> dict:
    """What this account's imported lists left waiting for a later day."""
    status = imports.queue_status(user) or {
        "waiting": 0, "songs": 0, "perDay": config.IMPORT_MUSIC_DAILY_SONGS,
        "days": 0, "leftToday": wants.import_allowance(user, media.MUSIC),
        "nextAt": None}
    return {"version": config.API_VERSION, **status}


@router.delete("/import/queue")
def delete_import_queue(user: jellyfin.User = Depends(caller)) -> dict:
    """Stop asking for anything this account's imported lists left waiting.

    A music list still being looked up is stopped as well, or it would only
    refill the queue a row later.
    """
    removed, stopped = imports.clear_queue(user)
    return {"version": config.API_VERSION, "removed": removed,
            "listsStopped": stopped}


@router.get("/import/{import_id}")
def get_import(import_id: str,
               user: jellyfin.User = Depends(caller)) -> dict:
    """How far one list has got, and what each of its rows matched."""
    return _import_state(user, import_id)


@router.post("/import/{import_id}/stop")
def post_import_stop(import_id: str,
                     user: jellyfin.User = Depends(caller)) -> dict:
    """Stop looking up a list. What it already asked for stays asked for."""
    if imports.get(user, import_id) is None:
        raise HTTPException(status_code=404, detail="No such list.")
    imports.stop_list(user, import_id)
    return _import_state(user, import_id)


@router.post("/import/{import_id}/confirm")
def post_import_confirm(import_id: str,
                        user: jellyfin.User = Depends(caller),
                        lines: list[int] = Body(..., embed=True)) -> dict:
    """Ask for the rows whose line numbers these are.

    Line numbers rather than item keys, because a line is what the person
    looking at the list chose and an item key is what this service matched it
    to. Sending the key back would let a client ask for something the review
    it was shown never offered.
    """
    if imports.ask_for_lines(user, import_id, set(lines), final=True) is None:
        raise HTTPException(status_code=404, detail="No such list.")
    return _import_state(user, import_id)


@router.post("/import/{import_id}/ignore")
def post_import_ignore(import_id: str, lines: list[int] = Body(default=[], embed=True),
                       user: jellyfin.User = Depends(caller)) -> dict:
    if imports.ignore_lines(user, import_id, set(lines)) is None:
        raise HTTPException(status_code=404, detail="No such list.")
    return _import_state(user, import_id)


@router.post("/import/{import_id}/replace")
def post_import_replace(import_id: str, line: int = Body(...), hit: dict = Body(...),
                        user: jellyfin.User = Depends(caller)) -> dict:
    if imports.get(user, import_id) is None:
        raise HTTPException(status_code=404, detail="No such list.")
    try:
        imports.replace_row(user, import_id, line, hit)
    except wants.Denied as denied:
        raise HTTPException(status_code=400, detail=str(denied)) from denied
    return _import_state(user, import_id)


def _import_state(user: jellyfin.User, import_id: str) -> dict:
    """One list, in the shape a client reads.

    `rows` is sent whole rather than grouped. A client's grouping is its own
    business -- EchoFin has one screen per section and the web page has four
    headings on one -- and the state on each row is what both are built from.

    Exact matches are asked for while the list is being looked up, so a row
    that has already been dealt with is sent as `held`, with what became of it
    as its `detail`: a client written for the two-step importer then offers
    only the near misses still waiting for a decision, which is what is left
    to confirm.

    A report's `waiting` rows are also in `asked`, marked "(waiting)". A client
    from before the queue reads only asked, already and refused, and would
    otherwise say nothing about most of a long list. A client that reads
    `waiting` takes those out of `asked`.
    """
    batch = imports.get(user, import_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="No such list.")
    report = imports.report(batch)
    if not any(report.values()):
        report = None
    elif report["waiting"]:
        report = dict(report, asked=report["asked"] + [
            f"{line} (waiting)" for line in report["waiting"]])
    return {
        "version": config.API_VERSION,
        "importId": batch["id"],
        "medium": batch["medium"],
        "unit": batch["unit"],
        "filename": batch["filename"],
        # `reading` and `asking` are the two states worth asking about again;
        # a client polls on those and stops on the rest.
        "state": batch["state"],
        "done": batch["done"],
        "total": batch["total"],
        "duplicates": batch.get("duplicates", 0),
        "blanks": batch.get("blanks", 0),
        "skipped": batch.get("skipped", []),
        # Type words this did not know, with how many rows had each. Those
        # rows were read as the list's unit rather than left out.
        "unknownTypes": batch.get("unknown_types", {}),
        "hasOriginalFile": batch.get("has_source", False),
        "rows": [_row_for_client(row) for row in batch.get("rows", [])],
        "report": report,
        # The Jellyfin playlist this list fills, when it was given one: its
        # name, how many songs are in it, and how many will be when they turn
        # up in the library.
        "playlist": playlists.summary(batch["id"], batch.get("playlist")),
        # Every playlist the list fills, the one above first: a file can name
        # its own playlists in a column, the way a whole-library export does.
        "playlists": playlists.summaries(batch["id"], batch),
        # Playlists the file named that were not made, and why.
        "playlistsRefused": batch.get("playlists_refused", []),
        "error": batch.get("error"),
        "remainingToday": _import_remaining(user, batch),
        # Music lists have their own allowance, counted in songs; None for an
        # account it does not limit.
        "importAllowance": ({
            "leftToday": wants.import_allowance(user, media.MUSIC),
            "songsPerDay": config.IMPORT_MUSIC_DAILY_SONGS,
            "albumSongs": config.IMPORT_ALBUM_SONGS,
            "artistSongs": config.IMPORT_ARTIST_SONGS,
        } if batch["medium"] == media.MUSIC else None),
    }


#: What a row that was acted on says to a client, by its outcome.
_OUTCOME_DETAIL = {
    imports.ASKED: "Asked for.",
    imports.SENDING: "Being asked for.",
    imports.ALREADY: "Already asked for.",
    imports.WAITING: "Waiting for a later day.",
    imports.LEFT: "Left out.",
}


def _row_for_client(row: dict) -> dict:
    """One row as a client reads it: dealt-with rows as held, saying how."""
    outcome = row.get("outcome") or ""
    if not outcome:
        return row
    detail = (f"Refused: {row.get('outcomeDetail') or 'no reason given.'}"
              if outcome == imports.REFUSED
              else _OUTCOME_DETAIL.get(outcome, outcome))
    return dict(row, state=imports.HELD, detail=detail)


def _import_remaining(user: jellyfin.User, batch: dict) -> int | None:
    """What a client may spend on this list today, in the units it prices by.

    EchoFin walks the ticked rows against this, priced by the ordinary costs,
    and says that whatever does not fit "will be refused". For a list of music
    that is no longer true -- the rest waits -- so a capped account is given
    enough to cover every row it could tick, and a client from before the
    queue says nothing rather than something false. `importAllowance` has the
    real numbers.
    """
    if batch["medium"] != media.MUSIC:
        return wants.allowance(user, batch["medium"])
    if wants.import_allowance(user, media.MUSIC) is None:
        return None
    return sum(media.cost(media.MUSIC, (row.get("hit") or {}).get("unit")
                          or batch.get("unit") or "")
               for row in batch.get("rows", []))
