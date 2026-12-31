"""Jellyfin client. Jellyfin is the single library of record for Nextup.

Two things here are load-bearing:

* `user_from_token` is the whole of the JSON API's authentication and has no
  fallback of any kind.
* `owned_index` decides whether a request has arrived, and it decides it on
  provider ids rather than on titles. Measured on the library this was built
  against, 430 of 431 films carry a TMDB id and 125 of 126 series carry both a
  TMDB and a TVDB id -- the same ids Radarr and Sonarr are asked for. Matching
  on a title instead would reintroduce a whole class of near-miss that exact
  ids simply do not have.
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import httpx

from . import config, logs

log = logs.get("jellyfin")

def _headers() -> dict:
    """This service's own credential, read now rather than at import.

    It was a module-level dict, and that made the setup page a lie: signing in
    stored a credential, every later call went on using the empty string this
    was built from at boot, and nothing worked until somebody restarted the
    container. A fresh install is precisely the case with no token at import.
    """
    return {
        "Authorization": f'MediaBrowser Token="{config.JELLYFIN_TOKEN}"',
        "Accept": "application/json",
    }

_TIMEOUT = httpx.Timeout(30.0, connect=10.0)

# Listing an account's whole book library is the one request here that can
# take longer than that on a healthy server. Matt's two book libraries took 15
# and 22 seconds on a quiet server and 55 and 61 while Jellyfin ran a library
# scan (2026-11-01), so every scan made the listing time out: arrivals went
# unnoticed, followed series went unlooked-at, and the shelves went stale until
# the next quiet read. Two minutes covers a scan with room to spare; every
# other request keeps the ordinary timeout.
_LISTING_TIMEOUT = httpx.Timeout(120.0, connect=10.0)

#: How many items one listing request asks for. Every library this has been
#: pointed at fits in one page, so the paging below costs nothing on them; it
#: exists so that a library which does not still gets a right answer instead of
#: a short one.
_PAGE = 5000

#: How many book libraries are listed at the same time. Jellyfin reads several
#: side by side faster than in turn, but each listing is heavy work for it, so
#: a server with many libraries gets a few at a time rather than all at once.
_BOOK_LISTINGS_AT_ONCE = 3

# The credential check answers a health endpoint, and the container's health
# probe gives that endpoint ten seconds. The ordinary timeout would spend all
# of them waiting on a server that is merely slow.
_CREDENTIAL_TIMEOUT = httpx.Timeout(5.0, connect=3.0)

#: Collection type of a Jellyfin view, per medium this service serves.
COLLECTION_TYPES = {"movie": "movies", "series": "tvshows",
                    "music": "music", "book": "books",
                    # The audiobook fork's own library kind. A stock Jellyfin
                    # has no such view, so podcasts are simply never offered
                    # against one.
                    "podcast": "podcasts"}


def normalise_id(value: str) -> str:
    """Jellyfin quotes item ids both dashed and undashed. Compare one way."""
    return (value or "").replace("-", "").lower()


@dataclass(frozen=True, slots=True)
class User:
    id: str
    name: str
    is_admin: bool = False

    @property
    def key(self) -> str:
        """How this account is written in the ledger.

        Jellyfin's own account id, not the display name. The name was the key
        until 2026-09-02, and it moves: renaming an account emptied that
        listener's request list and refunded their daily allowance, and
        recreating a name inherited a stranger's outstanding requests. The id
        is in hand on both identity paths, so nothing had to be looked up to
        get this right.
        """
        return self.id


@dataclass(frozen=True, slots=True)
class Owned:
    """What the library already holds, keyed the way the arrs identify things.

    `series_item_ids` maps a **TVDB** id to Jellyfin's own item id, which is
    what makes an episode count askable. TVDB alone, because that is what the
    only reader looks up: a series ledger key is `tvdb:<id>`. It held both TVDB
    and TMDB ids under bare keys, which is one namespace pretending to be two --
    both are small integers, so a series whose TMDB id happened to equal another
    series' TVDB id answered for the wrong show, and its episode count could
    close somebody else's request.

    The count itself is deliberately NOT here: this fork returns neither
    `RecursiveItemCount` nor `ChildCount` on a Series however they are requested
    (measured, both come back null), so the only route to it is asking about
    episodes -- and asking about every episode in the library is a 24 MB,
    six-second answer to a question only ever asked about the two or three
    series somebody is waiting on.
    """
    movie_tmdb: frozenset[str] = frozenset()
    series_tvdb: frozenset[str] = frozenset()
    series_tmdb: frozenset[str] = frozenset()
    series_item_ids: dict[str, str] = field(default_factory=dict)


def _client(timeout: httpx.Timeout | None = None) -> httpx.Client:
    if timeout is None:
        timeout = _TIMEOUT
    return httpx.Client(base_url=config.JELLYFIN_URL, headers=_headers(),
                        timeout=timeout)


def _to_user(dto: dict) -> User:
    """A Jellyfin UserDto as this app's user. Administrator means keyholder."""
    policy = dto.get("Policy") or {}
    return User(id=dto["Id"], name=dto["Name"],
                is_admin=bool(policy.get("IsAdministrator")))


class TokenRejected(Exception):
    """The caller's Jellyfin access token is missing, malformed, or unknown."""


class JellyfinUnavailable(Exception):
    """Jellyfin could not be reached, so no token can be judged either way."""


#: How long a credential verdict is reused for. Only the browser pages ask for
#: a cached answer: they ask on every page load, and a Jellyfin round trip per
#: load to render a banner that is almost always absent is not worth paying.
CREDENTIAL_CACHE_SECONDS = 60

_credential_verdict: tuple[float, bool] | None = None


def credential_rejected(force: bool = True) -> bool:
    """Whether Jellyfin is actively refusing this service's own API key.

    True means a person has to act: the key was revoked, or the server stopped
    accepting the form it is sent in. Everything else -- a refused connection,
    a timeout, a 5xx -- is Jellyfin having a moment, which this service cannot
    fix and which passes on its own, so it reads as False rather than flapping
    on somebody else's restart.

    `force=False` accepts an answer up to `CREDENTIAL_CACHE_SECONDS` old.
    """
    global _credential_verdict
    if not force and _credential_verdict is not None:
        asked_at, verdict = _credential_verdict
        if time.monotonic() - asked_at < CREDENTIAL_CACHE_SECONDS:
            return verdict
    try:
        with httpx.Client(base_url=config.JELLYFIN_URL, headers=_headers(),
                          timeout=_CREDENTIAL_TIMEOUT) as c:
            resp = c.get("/System/Info")
    except httpx.HTTPError:
        # Not cached. An unreachable Jellyfin is not a verdict about the
        # credential, and storing it as one would keep saying "fine" for a
        # minute after the server comes back refusing.
        return False
    verdict = resp.status_code in (401, 403)
    _credential_verdict = (time.monotonic(), verdict)
    return verdict


def _users() -> list[dict]:
    """Resolve browser identities without turning a server outage into a 500."""
    try:
        with _client() as c:
            users = c.get("/Users").raise_for_status().json()
        if not isinstance(users, list):
            raise ValueError("unreadable account list")
        return users
    except (httpx.HTTPError, ValueError) as exc:
        raise JellyfinUnavailable("Jellyfin could not load its accounts. Try again later.") from exc


class PushUnavailable(Exception):
    """This Jellyfin cannot put a notification on anybody's phone.

    A stock server has no such thing at all, and Matt's fork answers the same
    way while its sending key is not set up or cannot be read.
    """


def notify_user(user_id: str, payload: dict) -> dict:
    """Ask Jellyfin to put one notification on every phone an account uses.

    The fork's `POST /Podcasts/Push/Users/{id}/Notify`, with this service's own
    credential, which counts as an administrator's. Returns its counts
    (`Sent`, `Failed`, `Dropped`). Raises PushUnavailable when the server
    cannot send, LookupError when it has no such account, and
    JellyfinUnavailable when it does not answer or turns the request away.
    """
    try:
        with _client() as client:
            resp = client.post(f"/Podcasts/Push/Users/{user_id}/Notify", json=payload)
    except httpx.HTTPError as exc:
        raise JellyfinUnavailable(f"Jellyfin did not answer: {exc}") from exc
    if resp.status_code == 404:
        said = resp.text[:200]
        if "does not send" in said or not said.strip():
            # An empty 404 is a server with no such route: a stock Jellyfin.
            raise PushUnavailable(said.strip() or "no notification route")
        raise LookupError(f"Jellyfin has no account {user_id}: {said}")
    if resp.status_code >= 400:
        raise JellyfinUnavailable(f"Jellyfin answered {resp.status_code}: {resp.text[:200]}")
    try:
        found = resp.json()
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def all_users() -> dict[str, str]:
    """Every Jellyfin account, as casefolded display name to account id.

    Only the ledger rekey needs this, and only once.
    """
    users = _users()
    return {dto["Name"].casefold(): dto["Id"] for dto in users}


def accounts() -> list[User]:
    """Every Jellyfin account, carrying whether each one is an administrator.

    `all_users` answers a name-to-id question and drops the policy, which is
    the half that decides who is capped -- so a page about allowances needs
    this one and not that one.
    """
    users = _users()
    return [_to_user(dto) for dto in users]


def user(name: str | None = None) -> User:
    """Resolve a proxy-supplied username to the matching Jellyfin account."""
    name = name or config.JELLYFIN_USER
    if not name:
        raise LookupError("no signed-in user and no JELLYFIN_USER configured")
    users = _users()
    for dto in users:
        if dto["Name"].casefold() == name.casefold():
            return _to_user(dto)
    log.warning("no Jellyfin account matches signed-in user %r", name)
    raise LookupError(f"no Jellyfin user named {name!r}")


def account(reference: str) -> User:
    """The account this display name or account id names.

    Two ways of saying it because both are what a caller has: a person types
    a name, and a client that already listed the accounts holds ids. Matching
    the id first means a display name that happens to look like one cannot
    shadow the account it belongs to.
    """
    wanted = (reference or "").strip()
    if not wanted:
        raise LookupError("no account named")
    users = _users()
    for dto in users:
        if normalise_id(dto["Id"]) == normalise_id(wanted):
            return _to_user(dto)
    for dto in users:
        if dto["Name"].casefold() == wanted.casefold():
            return _to_user(dto)
    raise LookupError(f"no Jellyfin account named {reference!r}")


def user_from_token(token: str) -> User:
    """The account a caller's own Jellyfin access token belongs to.

    Deliberately without a fallback. `GET /Users/Me` answers 200 only for a
    real user token: a service API key carries no user context and is refused,
    and an unknown token is refused. Outages do not invalidate a token.

    The header resolver the browser pages use falls back to `JELLYFIN_USER`
    when no identity is present. That fallback must never be reachable from
    here -- the API path is not behind the proxy, so it would hand any caller
    the owner's requests and the owner's daily allowance.
    """
    if not token:
        raise TokenRejected("no access token")
    headers = {"Authorization": f'MediaBrowser Token="{token}"',
               "Accept": "application/json"}
    try:
        with httpx.Client(base_url=config.JELLYFIN_URL, headers=headers,
                          timeout=_TIMEOUT) as c:
            resp = c.get("/Users/Me")
    except httpx.HTTPError as exc:
        log.error("token introspection unreachable fingerprint=%s (%s)",
                  logs.fingerprint(token), exc)
        raise JellyfinUnavailable(str(exc)) from exc
    if resp.status_code not in (200, 401, 403):
        raise JellyfinUnavailable("Jellyfin is not answering. Try again later.")
    if resp.status_code != 200:
        log.warning("token rejected fingerprint=%s status=%d",
                    logs.fingerprint(token), resp.status_code)
        raise TokenRejected(f"Jellyfin answered {resp.status_code}")
    try:
        found = _to_user(resp.json())
    except (ValueError, KeyError) as exc:
        log.error("token introspection returned an unreadable user "
                  "fingerprint=%s", logs.fingerprint(token))
        raise JellyfinUnavailable("Jellyfin returned an unreadable user") from exc
    log.info("token accepted fingerprint=%s user=%s keyholder=%s",
             logs.fingerprint(token), found.name, found.is_admin)
    return found


def token_from_header(value: str | None) -> str:
    """The Token= field of a Jellyfin `Authorization` header, or "".

    Clients send the whole handshake rather than a bare token --
    `MediaBrowser Token="abc", Client="EchoFin", Device="iPhone"` -- and the
    order of those fields is not guaranteed, so it is picked out by name.
    """
    if not value:
        return ""
    for part in value.split(","):
        key, sep, raw = part.strip().partition("=")
        if sep and key.strip().rpartition(" ")[2].casefold() == "token":
            return raw.strip().strip('"')
    return ""


def library_ids(medium: str) -> list[str]:
    """Jellyfin view ids this medium covers.

    Configured ids win. With none, every view of the matching collection type
    is used, which is right on almost every server and saves an install from
    copying ids out of a browser URL.
    """
    configured = {
        "movie": config.MOVIE_LIBRARY_IDS,
        "series": config.SERIES_LIBRARY_IDS,
        "music": config.MUSIC_LIBRARY_IDS,
        "book": config.BOOK_LIBRARY_IDS,
        "podcast": config.PODCAST_LIBRARY_IDS,
    }.get(medium, [])
    if configured:
        return configured
    wanted = COLLECTION_TYPES.get(medium)
    if not wanted:
        return []
    try:
        with _client() as c:
            views = c.get("/Library/VirtualFolders").raise_for_status().json()
    except httpx.HTTPError as exc:
        # Raised, not swallowed into an empty list. An empty list means "this
        # server has no library of that kind", which is a settled fact worth
        # caching; an outage is not, and caching one would leave every medium
        # with no library ids until somebody restarted the process. Empty
        # library ids are exactly what tells a client to show no control at
        # all, so that failure is silent and total.
        log.error("could not list Jellyfin libraries for %s (%s)", medium, exc)
        raise JellyfinUnavailable(str(exc)) from exc
    return [normalise_id(v["ItemId"]) for v in views
            if v.get("CollectionType") == wanted]


def owned_index() -> Owned:
    """Provider ids of everything already in the film and TV libraries.

    One request per medium rather than one per lookup: a client asking about
    twenty search hits would otherwise be twenty round trips to answer a
    question one page of ids already answers.
    """
    movie_tmdb: set[str] = set()
    series_tvdb: set[str] = set()
    series_tmdb: set[str] = set()
    item_ids: dict[str, str] = {}

    for item in _items("movie", "Movie", fields="ProviderIds"):
        if tmdb := _provider(item, "Tmdb"):
            movie_tmdb.add(tmdb)

    for item in _items("series", "Series", fields="ProviderIds"):
        tvdb = _provider(item, "Tvdb")
        tmdb = _provider(item, "Tmdb")
        if tvdb:
            series_tvdb.add(tvdb)
            item_ids[tvdb] = item["Id"]
        if tmdb:
            series_tmdb.add(tmdb)

    log.info("owned index movies=%d series=%d", len(movie_tmdb), len(series_tvdb))
    return Owned(frozenset(movie_tmdb), frozenset(series_tvdb),
                 frozenset(series_tmdb), item_ids)


#: The season number Jellyfin files specials under. Excluded from the count,
#: because the number it is compared against is Sonarr's
#: `statistics.episodeCount`, which does not include them -- so a series with
#: specials in the library reached the total while real episodes were still
#: missing. Six series on the deployment this was found on hold specials, one
#: of them thirty-three of them.
SPECIALS_SEASON = 0

#: The most episodes one file is believed to hold. Two is a double-length
#: finale and three is a cartoon's three shorts; those are the only lengths in
#: the library this was measured on (105 such files across 10 of 89 series). A
#: span far past that is a file name read wrong, and believing it would count
#: episodes that are not here and close a request early, so such a file counts
#: as the one episode it certainly is.
MOST_EPISODES_IN_ONE_FILE = 10

#: How long a series' count of episodes sharing a file is kept while its two
#: totals stand still. The totals are the cheap test for a change and catch
#: nearly every one; this covers the one they cannot see, a single episode
#: replaced by a file that also holds the next.
_SHARED_FILES_SECONDS = 3600

# Per series item: the two totals the listing was read against, the episodes
# found beyond one a file, and when that stops being believed. One listing
# serves every reader, and the network read never holds the lock.
_shared_files: dict[str, tuple[int, int, int, float]] = {}
_shared_files_guard = threading.Lock()


def episode_count(item_id: str) -> int | None:
    """Aired-season episodes of one series in the library, or None if unknown.

    Specials are left out on purpose, and that is half the subtlety here. This
    number is only ever compared with Sonarr's aired total, which counts no
    specials at all -- so counting them made a request for a series with a
    special in the library close before the episodes somebody asked for had
    arrived.

    The other half is a file that holds more than one episode. Jellyfin lists
    it as one item running from `IndexNumber` to `IndexNumberEnd`, and Sonarr
    counts every episode in it. Counting items made a series fall short of a
    total it had reached: Friends, all 236 episodes here in 234 files, waited
    for two months as "234 of 236", and Dexter's Laboratory, three shorts to a
    file, read "81 of 220" with 213 in the library (2026-12-06).

    `limit=0` with the total requested makes each of the two totals a
    fifty-byte answer. The episodes themselves are listed only when a total
    has moved since the last listing, or that listing is an hour old: the
    listing is 109 kB against 100 bytes for the pair, measured on a
    154-episode series.

    None means Jellyfin could not be asked, which is not the same as zero and
    must not be read as one: zero closes nothing but says the series has not
    started arriving, while unknown should leave a request exactly as it was.
    """
    if not item_id:
        return None
    total = _episode_total(item_id)
    if total is None:
        return None
    specials = _specials_total(item_id)
    if specials is None:
        # The total is known and how much of it to discount is not, so the
        # honest answer is that the count is unknown. Returning the total
        # would be the very over-count this exists to stop.
        return None
    files = max(0, total - specials)
    if not files:
        # No aired-season file, so none that could hold two episodes.
        return 0
    shared = _episodes_sharing_a_file(item_id, total, specials)
    if shared is None:
        # The files are counted and how many episodes they hold is not. The
        # file count alone is the under-count this exists to stop, and a
        # number that is known to be wrong is worse than none.
        return None
    return files + shared


def _episodes_sharing_a_file(item_id: str, total: int,
                             specials: int) -> int | None:
    """How many aired-season episodes of one series are in a file with an earlier one.

    What has to be added to the count of files to get the count of episodes:
    one for a file of two, two for a file of three. Kept for as long as both
    totals read the same, up to `_SHARED_FILES_SECONDS`. None where the
    episodes could not be listed.
    """
    now = time.monotonic()
    with _shared_files_guard:
        kept = _shared_files.get(item_id)
    if kept is not None and kept[:2] == (total, specials) and now < kept[3]:
        return kept[2]
    try:
        with _client() as c:
            episodes = _all_items(c, {
                "parentId": item_id,
                "includeItemTypes": "Episode",
                "recursive": "true",
                "enableImages": "false",
                "enableUserData": "false",
                "limit": _PAGE,
            })
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("episode listing failed for %s (%s)", item_id, exc)
        return None
    shared = 0
    for episode in episodes:
        if not isinstance(episode, dict):
            continue
        if episode.get("ParentIndexNumber") == SPECIALS_SEASON:
            # A special is discounted whole, however many it holds.
            continue
        shared += _episodes_in_file(episode) - 1
    if len(episodes) == total:
        with _shared_files_guard:
            _shared_files[item_id] = (total, specials, shared,
                                      now + _SHARED_FILES_SECONDS)
    # Otherwise the library moved between the total and the listing. This
    # answer is the best there is, and the next read lists again.
    log.info("episodes series=%s files=%d specials=%d sharing a file=%d",
             item_id, max(0, total - specials), specials, shared)
    return shared


def _episodes_in_file(episode: dict) -> int:
    """How many episodes one library item stands for: one, or the span its file covers."""
    first = episode.get("IndexNumber")
    last = episode.get("IndexNumberEnd")
    if not isinstance(first, int) or not isinstance(last, int):
        # An ordinary episode carries no `IndexNumberEnd` at all.
        return 1
    held = last - first + 1
    if held < 1 or held > MOST_EPISODES_IN_ONE_FILE:
        return 1
    return held



def _episode_total(item_id: str) -> int | None:
    """Every episode of one series in the library, specials included."""
    try:
        with _client() as c:
            data = c.get("/Items", params={
                "parentId": item_id,
                "includeItemTypes": "Episode",
                "recursive": "true",
                "limit": 0,
                "enableTotalRecordCount": "true",
                "enableImages": "false",
                "enableUserData": "false",
            }).raise_for_status().json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("episode count failed for %s (%s)", item_id, exc)
        return None
    count = data.get("TotalRecordCount")
    return count if isinstance(count, int) else None


def _specials_total(item_id: str) -> int | None:
    """Specials of one series in the library.

    `/Shows/{id}/Episodes` takes a season number, which `/Items` does not --
    that is why this is a different endpoint from the one above rather than
    the same one with a filter.
    """
    try:
        with _client() as c:
            data = c.get(f"/Shows/{item_id}/Episodes", params={
                "season": SPECIALS_SEASON,
                "limit": 0,
                "enableTotalRecordCount": "true",
                "enableImages": "false",
                "enableUserData": "false",
            }).raise_for_status().json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("specials count failed for %s (%s)", item_id, exc)
        return None
    count = data.get("TotalRecordCount")
    return count if isinstance(count, int) else None


def recommendation_items_for_user(
    medium: str,
    uid: str,
    libraries: list[str] | tuple[str, ...],
) -> list[dict]:
    """Every recommendable item with one user's play state attached.

    This is intentionally separate from ``owned_index``. Arrival checks need
    only provider ids and must stay cheap; recommendations need descriptive
    metadata and, critically, ``userId`` so one account's watching does not
    become another account's taste profile.
    """
    item_type = {"movie": "Movie", "series": "Series",
                 "podcast": "Podcast"}.get(medium)
    if not item_type:
        return []
    # ProviderIds rides along so the ranker can ask TMDb what else people who
    # liked this watched. One extra field on a request already being made, not
    # a second pass: asking per item would be one round trip per seed.
    fields = ("Genres,People,Studios,CommunityRating,DateCreated,UserData,"
              "ProviderIds")
    found: dict[str, dict] = {}
    try:
        with _client() as c:
            for library in libraries:
                for item in _all_items(c, {
                    "parentId": library,
                    "includeItemTypes": item_type,
                    "recursive": "true",
                    "fields": fields,
                    "userId": uid,
                    "limit": _PAGE,
                }):
                    if item_id := item.get("Id"):
                        found[normalise_id(item_id)] = item
    except (httpx.HTTPError, ValueError) as exc:
        log.error("%s recommendation library read failed user=%s (%s)",
                  medium, uid, exc)
        raise JellyfinUnavailable(str(exc)) from exc
    return list(found.values())


def podcasts_owned() -> list[dict]:
    """Every podcast in the podcast libraries, with the ids the fork wrote on it.

    Raises `JellyfinUnavailable` rather than answering empty, for the reason
    `_items` does: an empty index would offer every podcast the library holds
    as one to add.
    """
    return _items("podcast", "Podcast", fields="ProviderIds")


def item_with_path(item_id: str, user_id: str) -> dict | None:
    """One item, including where its file actually is. None when unknown.

    `Path` is withheld from a client without administrator rights, and this
    service holds an administrator token where a listener's client does not --
    which is the whole reason a request to describe something comes through
    here rather than going straight from the client to describarr.

    The **token** is what decides whether `Path` comes back, not `userId`.
    Measured against the live server: the same item read with this token
    answers with its path under an administrator's id and under a
    non-administrator's alike. So the caller's own id is passed, which is what
    `userId` is actually for -- user data -- and no administrator's id has to
    be found or stored to ask this question.

    `userId` is not optional. `/Items/{id}` without it answers **400**, which
    read as "no such item" would have turned every describe request into "that
    has no file on the server".
    """
    try:
        with _client() as c:
            response = c.get(f"/Items/{item_id}",
                             params={"userId": user_id, "fields": "Path"})
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return response.json()
    except httpx.HTTPError as exc:
        log.warning("item lookup failed id=%s: %s", item_id, exc)
        raise JellyfinUnavailable(str(exc)) from exc


#: How many ids one `/Items?ids=` read carries. An id is 32 characters and a
#: comma, so a hundred keeps the address near 3.3 KB, well inside what any
#: proxy between here and Jellyfin passes.
_IDS_PER_READ = 100


def items_by_id(item_ids: list[str], user_id: str, fields: str) -> list[dict]:
    """Several items read at once, in whatever order Jellyfin answers.

    The batch form of `item_with_path`, for a list of books answered together:
    a whole series marked from the library is one read rather than one per
    book. An id Jellyfin does not know is simply absent from the answer.
    Raises `JellyfinUnavailable` when Jellyfin cannot be asked, so a caller can
    tell "no such book" from "nobody answered".
    """
    found: list[dict] = []
    try:
        with _client() as c:
            for start in range(0, len(item_ids), _IDS_PER_READ):
                found.extend(_all_items(c, {
                    "ids": ",".join(item_ids[start:start + _IDS_PER_READ]),
                    "userId": user_id,
                    "fields": fields,
                    "limit": _PAGE,
                }))
    except httpx.HTTPError as exc:
        log.warning("items lookup failed count=%d: %s", len(item_ids), exc)
        raise JellyfinUnavailable(str(exc)) from exc
    return found


def _items(medium: str, item_type: str, fields: str) -> list[dict]:
    """Every item of one type across a medium's libraries."""
    out: list[dict] = []
    libraries = library_ids(medium)
    if not libraries:
        return out
    try:
        with _client() as c:
            for lib in libraries:
                out.extend(_all_items(c, {
                    "parentId": lib,
                    "includeItemTypes": item_type,
                    "recursive": "true",
                    "fields": fields,
                    "limit": _PAGE,
                }))
    except httpx.HTTPError as exc:
        # Raised, not swallowed into an empty list, for the same reason
        # `library_ids` raises: an empty index is a settled fact about a
        # library, and an outage is not. Returned as one it made every film and
        # series read as not owned, which marks things the library already
        # holds as askable and every outstanding request as not yet arrived --
        # and the caller then cached that answer for a quarter of an hour.
        log.error("library index for %s failed (%s)", medium, exc)
        raise JellyfinUnavailable(str(exc)) from exc
    return out


def _all_items(client: httpx.Client, params: dict) -> list[dict]:
    """Every item matching `params`, following Jellyfin's paging to the end.

    `limit` bounds a page, not an answer, and a listing that stopped at the
    first page was a silent wrong answer rather than a slow one: books past the
    cap read as not owned, so the library offered to acquire things it already
    held. The book library here is 3,352 items against a 5,000 page, which is
    close enough that the failure was a matter of time.

    One request for a library that fits in a page, which is every library this
    has ever been pointed at -- `TotalRecordCount` says whether there is more
    before anything asks for it.
    """
    collected: list[dict] = []
    start = 0
    while True:
        page = dict(params, startIndex=start)
        data = client.get("/Items", params=page).raise_for_status().json()
        items = data.get("Items") or []
        collected.extend(items)
        total = data.get("TotalRecordCount")
        if not items or total is None or len(collected) >= total:
            if total is not None and len(collected) < total:
                # A page that came back empty while Jellyfin still claims more.
                # Stopping is right -- looping would not end -- but the answer
                # is short and nothing else would say so.
                log.error("library listing stopped at %d of %d items that "
                          "Jellyfin reports; the rest will read as absent",
                          len(collected), total)
            return collected
        start = len(collected)


def _provider(item: dict, name: str) -> str:
    """One provider id off an item, as a string, or "" when it has none."""
    ids = item.get("ProviderIds") or {}
    for key, value in ids.items():
        if key.casefold() == name.casefold() and value:
            return str(value).strip()
    return ""


# --- Books -------------------------------------------------------------------

#: Everything the book engine needs to both rank and describe an audiobook.
#: Requested explicitly because Jellyfin omits most of it by default.
_BOOK_FIELDS = (
    "ProviderIds,Genres,UserData,DateCreated,People,Overview,RunTimeTicks,"
    "SeriesName,IndexNumber,ParentIndexNumber,AlbumArtist"
)


def books(uid: str) -> list[dict]:
    """Every audiobook this account can see, with its own play state attached.

    `userId` is not optional here. The play state, the favourites and the
    ratings are what the taste model is built from, and a listing fetched
    without it would make one person's history into everybody's profile.

    The audiobook fork excludes owned multi-part children by default, so this
    returns whole books rather than parts.

    The libraries are listed at the same time, and the books come back in
    library order all the same. Listed in turn, the three book libraries here
    took 3.8 to 4.6 seconds on a quiet server, and 2.5 to 3.0 asked together
    (2026-12-03); every shelf build waits for this listing.
    """
    libraries = library_ids("book")
    if not libraries:
        return []
    try:
        with ThreadPoolExecutor(
                max_workers=min(len(libraries), _BOOK_LISTINGS_AT_ONCE),
                thread_name_prefix="book-listing") as pool:
            listings = list(pool.map(lambda lib: _book_listing(lib, uid),
                                     libraries))
    except (httpx.HTTPError, ValueError) as exc:
        # Raised rather than returned empty. An empty book library is what
        # tells the engine there is nothing to recommend, and reporting an
        # outage as that would quietly empty somebody's shelf.
        log.error("book library read failed user=%s (%s)", uid, exc)
        raise JellyfinUnavailable(str(exc)) from exc
    return [item for listing in listings for item in listing]


def _book_listing(lib: str, uid: str) -> list[dict]:
    """One book library's audiobooks, each marked with the library it is in."""
    # The longer wait: see `_LISTING_TIMEOUT`.
    with _client(_LISTING_TIMEOUT) as c:
        items = _all_items(c, {
            "parentId": lib,
            "includeItemTypes": "AudioBook",
            "recursive": "true",
            "fields": _BOOK_FIELDS,
            "userId": uid,
            "limit": _PAGE,
        })
    # Which library each book is in: a GraphicAudio library's books
    # are matched by other rules (books.versions).
    for item in items:
        item["_library"] = lib
    return items


def books_named(title: str) -> list[dict]:
    """Audiobooks in the library whose name matches `title`, or [].

    A targeted read where `books()` is a whole-library one. Listing every
    audiobook to answer "is this one still here" costs 14 s and 3,700 rows;
    `searchTerm` answers it in a fifth of a second, and the caller does its own
    exact matching on what comes back -- Jellyfin's search is fuzzy, so this
    narrows the field and settles nothing.

    `userId` is deliberately absent. The question is whether the library still
    holds the book, not whether one account can see it, and the play state this
    would drag along is not wanted here.

    Raised rather than empty on failure, like every other read in this file: an
    empty answer means "gone", and reporting an outage as that is exactly the
    mistake this module keeps making a point of not making.
    """
    title = title.strip()
    libraries = library_ids("book")
    if not title or not libraries:
        return []
    out: list[dict] = []
    try:
        with _client() as c:
            for lib in libraries:
                resp = c.get("/Items", params={
                    "parentId": lib,
                    "includeItemTypes": "AudioBook",
                    "recursive": "true",
                    "searchTerm": title,
                    "fields": _BOOK_FIELDS,
                    "limit": 200,
                })
                resp.raise_for_status()
                out.extend(resp.json().get("Items") or [])
    except (httpx.HTTPError, ValueError) as exc:
        log.error("book search failed title=%r (%s)", title, exc)
        raise JellyfinUnavailable(str(exc)) from exc
    return out


def _admin_id() -> str:
    """Some administrator's id, which the full item read needs to be given.

    `GET /Items/{id}` answers 400 on this fork without a `userId`, even to this
    service's own key. Whose id makes no difference to the metadata it returns.
    """
    for account in accounts():
        if account.is_admin:
            return account.id
    raise JellyfinUnavailable("no administrator account to read items as")


def item_record(item_id: str) -> dict | None:
    """One item's whole metadata record, as the web editor reads it, or None.

    The whole record because it is what an update has to send back: this
    server assigns several fields unconditionally on update, so a partial body
    would blank whatever it left out.
    """
    try:
        with _client() as c:
            resp = c.get(f"/Items/{item_id}", params={"userId": _admin_id()})
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise JellyfinUnavailable(str(exc)) from exc


def update_item(record: dict) -> None:
    """Write back a whole record fetched with `item_record` and then amended."""
    try:
        with _client() as c:
            c.post(f"/Items/{record['Id']}", json=record).raise_for_status()
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        raise JellyfinUnavailable(str(exc)) from exc


#: Every playlist made here is its owner's alone. Jellyfin makes a new playlist public unless told
#: otherwise (``CreatePlaylistDto.IsPublic`` defaults to true), so every account on the server saw
#: every reading list, "Next Read — defender" included, and was offered to delete it (2026-10-10).
PRIVATE_PLAYLIST = False


def find_playlist(uid: str, name: str) -> str | None:
    """Id of this account's playlist with that name, or None."""
    with _client() as c:
        data = c.get("/Items", params={
            "includeItemTypes": "Playlist",
            "recursive": "true",
            "userId": uid,
            "limit": 500,
        }).raise_for_status().json()
    for item in data.get("Items", []):
        if item.get("Name") == name:
            return item["Id"]
    return None


def set_playlist(uid: str, name: str, item_ids: list[str]) -> str | None:
    """Create or update a playlist in place, so its id survives between runs.

    A playlist and not a collection: collections are server-global and a shelf
    belongs to one account. Updated in place because recreating it would churn
    the item id and reset whatever the client had scrolled to.
    """
    pid = find_playlist(uid, name)
    # Nothing to create from an empty first result. An existing playlist still
    # has to be cleared below, or a stale shelf survives indefinitely.
    if pid is None and not item_ids:
        return None
    with _client() as c:
        if pid is None:
            created = c.post("/Playlists", json={
                "Name": name, "Ids": item_ids, "UserId": uid,
                "MediaType": "Audio", "IsPublic": PRIVATE_PLAYLIST,
            }).raise_for_status().json()
            return created["Id"]
        existing = c.get(f"/Playlists/{pid}/Items",
                         params={"userId": uid, "limit": 5000}
                         ).raise_for_status().json()
        entry_ids = [i["PlaylistItemId"] for i in existing.get("Items", [])
                     if i.get("PlaylistItemId")]
        if entry_ids:
            c.request("DELETE", f"/Playlists/{pid}/Items",
                      params={"entryIds": ",".join(entry_ids)}
                      ).raise_for_status()
        if item_ids:
            c.post(f"/Playlists/{pid}/Items",
                   params={"ids": ",".join(item_ids), "userId": uid}
                   ).raise_for_status()
    return pid


def audio_items() -> list[dict]:
    """Every song in the library: id, title, credits and album.

    Followed page by page to the reported total, for the reason `_all_items`
    gives: a limit bounds a page, not an answer.
    """
    items: list[dict] = []
    try:
        with _client() as c:
            while True:
                page = c.get("/Items", params={
                    "includeItemTypes": "Audio", "recursive": "true",
                    "startIndex": len(items), "limit": 1000,
                    "fields": "Artists,AlbumArtist,Album",
                    "enableImages": "false", "enableUserData": "false",
                }).raise_for_status().json()
                found = page.get("Items") or []
                items.extend(found)
                if not found or len(items) >= page.get("TotalRecordCount", 0):
                    return items
    except (httpx.HTTPError, ValueError) as exc:
        raise JellyfinUnavailable(str(exc)) from exc


def audio_count() -> int:
    """How many songs the library holds. One cheap call."""
    try:
        with _client() as c:
            return int(c.get("/Items", params={
                "includeItemTypes": "Audio", "recursive": "true", "limit": 0,
            }).raise_for_status().json().get("TotalRecordCount", 0))
    except (httpx.HTTPError, ValueError) as exc:
        raise JellyfinUnavailable(str(exc)) from exc


def library_counts() -> dict[str, int]:
    """How many films, episodes, songs and audiobooks the library holds, by medium.

    Compared minute by minute to notice that something new has arrived
    (`notices`), so it must stay cheap: two small reads, about half a second
    between them, against listing anything. Episodes rather than series,
    because a series request settles as its episodes arrive.
    """
    try:
        with _client() as c:
            counts = c.get("/Items/Counts").raise_for_status().json()
            books = c.get("/Items", params={
                "includeItemTypes": AUDIOBOOK_TYPE, "recursive": "true", "limit": 0,
            }).raise_for_status().json()
        return {"movie": int(counts.get("MovieCount", 0)),
                "series": int(counts.get("EpisodeCount", 0)),
                "music": int(counts.get("SongCount", 0)),
                "book": int(books.get("TotalRecordCount", 0))}
    except (httpx.HTTPError, ValueError, TypeError, AttributeError) as exc:
        raise JellyfinUnavailable(str(exc)) from exc


def visible_playlists(uid: str) -> list[dict]:
    """The playlists this account can see: its own, shared ones, and open ones.

    Jellyfin does not say which are its own when asked with this service's
    key, so a caller must not take a name match here as ownership. Followed
    page by page: a playlist past the first page is one a name check missed.
    """
    found: list[dict] = []
    try:
        with _client() as c:
            while True:
                page = c.get("/Items", params={
                    "includeItemTypes": "Playlist", "recursive": "true",
                    "userId": uid, "startIndex": len(found), "limit": 500,
                }).raise_for_status().json()
                items = page.get("Items") or []
                found.extend(items)
                if not items or len(found) >= page.get("TotalRecordCount", 0):
                    return found
    except (httpx.HTTPError, ValueError) as exc:
        raise JellyfinUnavailable(str(exc)) from exc


def create_playlist(uid: str, name: str) -> str:
    """A new, empty music playlist owned by this account. Returns its id."""
    try:
        with _client() as c:
            return c.post("/Playlists", json={
                "Name": name, "Ids": [], "UserId": uid, "MediaType": "Audio",
                "IsPublic": PRIVATE_PLAYLIST,
            }).raise_for_status().json()["Id"]
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        raise JellyfinUnavailable(str(exc)) from exc


def playlist_items(uid: str, pid: str) -> list[str] | None:
    """The item ids in a playlist, in order. None when the playlist is gone."""
    try:
        with _client() as c:
            resp = c.get(f"/Playlists/{pid}/Items",
                         params={"userId": uid, "limit": 10000})
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return [item["Id"] for item in resp.json().get("Items") or []]
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        raise JellyfinUnavailable(str(exc)) from exc


def add_to_playlist(uid: str, pid: str, item_ids: list[str],
                    position: int | None = None) -> None:
    """Put songs into a playlist, at a 0-based position or at the end."""
    if not item_ids:
        return
    params = {"ids": ",".join(item_ids), "userId": uid}
    if position is not None:
        params["position"] = position
    try:
        with _client() as c:
            c.post(f"/Playlists/{pid}/Items", params=params).raise_for_status()
    except httpx.HTTPError as exc:
        raise JellyfinUnavailable(str(exc)) from exc


# --- Signing in as a person, rather than as this service ---------------------

#: What this service calls itself in Jellyfin's session list. A person looking
#: at the dashboard should be able to tell what authenticated.
_CLIENT_NAME = "Nextup"
_CLIENT_VERSION = "1"


def _handshake(device: str) -> str:
    """Jellyfin's authorisation header for a client that has no token yet."""
    return (f'MediaBrowser Client="{_CLIENT_NAME}", Device="{_CLIENT_NAME}", '
            f'DeviceId="{device}", Version="{_CLIENT_VERSION}"')


def authenticate(username: str, password: str, device: str,
                 base_url: str = "") -> tuple[str, User]:
    """Exchange a username and password for that account's access token.

    Used only by the browser pages. The JSON API never sees a password: its
    callers already hold a token, which is the whole reason it can be reached
    without a sign-in proxy in front of it.

    A refusal and an unreachable Jellyfin are different exceptions on purpose.
    "That password is wrong" and "the server is not answering" are different
    things to do next, and a page that says the first when it means the second
    sends somebody to reset a password that was never the problem.

    - Parameter base_url: a Jellyfin to try instead of the configured one. The
      setup page needs this: it used to write the typed address to the settings
      table *before* authenticating, so a wrong password still left the service
      pointed somewhere else, and the next library read sent this service's own
      API key there.
    """
    if not username or not password:
        raise TokenRejected("A username and a password are both needed.")
    try:
        with httpx.Client(base_url=base_url or config.JELLYFIN_URL,
                          timeout=_TIMEOUT,
                          headers={"Authorization": _handshake(device),
                                   "Accept": "application/json"}) as c:
            resp = c.post("/Users/AuthenticateByName",
                          json={"Username": username, "Pw": password})
    except httpx.HTTPError as exc:
        log.error("sign-in could not reach Jellyfin (%s)", exc)
        raise JellyfinUnavailable(str(exc)) from exc
    if resp.status_code in (400, 401, 403):
        log.warning("sign-in refused for %r (%d)", username, resp.status_code)
        raise TokenRejected("Jellyfin did not accept that username and password.")
    if resp.status_code >= 400:
        log.error("sign-in got %d from Jellyfin", resp.status_code)
        raise JellyfinUnavailable(f"Jellyfin answered {resp.status_code}.")
    try:
        body = resp.json()
        token = body["AccessToken"]
        dto = body["User"]
    except (ValueError, KeyError, TypeError) as exc:
        log.error("sign-in answer from Jellyfin would not parse (%s)", exc)
        raise JellyfinUnavailable("Jellyfin's answer could not be read.") from exc
    return token, _to_user(dto)


def awaits_first_setup(base_url: str) -> bool:
    """Whether the Jellyfin at this address is still on its own first-run page.

    It has no accounts until that is finished, and refuses every sign-in with
    the same 401 as a wrong password. False when it will not say: this only
    ever replaces a refusal with a more useful one, so not knowing leaves the
    ordinary refusal standing.
    """
    try:
        with httpx.Client(base_url=base_url, timeout=_TIMEOUT) as c:
            info = c.get("/System/Info/Public").raise_for_status().json()
    except (httpx.HTTPError, ValueError) as exc:
        log.info("could not ask whether Jellyfin is set up yet (%s)", exc)
        return False
    return isinstance(info, dict) and info.get("StartupWizardCompleted") is False


#: The item type an audiobook fork files whole books under. Stock Jellyfin has
#: no such type: its Books libraries hold `Book` items, which are ebooks, and
#: audiobooks on a stock server live in a music library as albums and tracks.
AUDIOBOOK_TYPE = "AudioBook"


def serves_audiobooks() -> bool | None:
    """Whether this Jellyfin files audiobooks as whole books.

    True on a fork that has the `AudioBook` item type, False on stock
    Jellyfin, None when the question could not be asked.

    It matters because a books library exists on both, and on stock Jellyfin it
    holds ebooks. Offering the book medium there would produce a search box
    that can ask for audiobooks and a library that can never show one arriving
    -- the exact silent absence this service is arranged against. Better to say
    plainly that books need the fork.

    Not folded into `library_ids`: a stock server's books library should still
    be *found*, so the doctor can say what it found and why it is not offered.
    """
    libraries = library_ids("book")
    if not libraries:
        return None
    try:
        with _client() as c:
            for lib in libraries:
                data = c.get("/Items", params={
                    "parentId": lib,
                    "includeItemTypes": AUDIOBOOK_TYPE,
                    "recursive": "true",
                    "limit": 1,
                }).raise_for_status().json()
                if data.get("TotalRecordCount"):
                    return True
        # Asked and answered zero. An empty library on a fork looks the same as
        # a stock server, which is the honest answer: nothing here says books
        # can be served, so nothing claims they can.
        return False
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("could not ask whether this Jellyfin serves audiobooks (%s)",
                    exc)
        return None
