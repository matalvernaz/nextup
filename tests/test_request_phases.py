"""A waiting request says where it is, in words.

Matt, 2026-12-02: a list that only says "on its way" sends people to check,
and check again. Each waiting book, film and series now says what its tool is
doing about it: downloading, stuck, being added, refused, failed, or nothing
usable found yet. Never a percentage, and never anything the tool itself
wrote. A download is stuck once it has stood still for REQUEST_STALLED_HOURS,
judged by watching it, not by the tool's word: Listenarr's records never say a
book's download has stalled, and a warning on a film's queue entry is not, by
itself, a download standing still. The list never waits on any of it.
"""
import threading
import time

import httpx

import harness

harness.setup(
    RADARR_URL="http://radarr.invalid", RADARR_API_KEY="k",
    RADARR_QUALITY_PROFILE_ID="4",
    SONARR_URL="http://sonarr.invalid", SONARR_API_KEY="k",
    SONARR_QUALITY_PROFILE_ID="4",
    LISTENARR_URL="http://listenarr.invalid", JELLYFIN_USER="",
)

from fastapi.testclient import TestClient  # noqa: E402

from app import (api, config, jellyfin, main, media, phases,  # noqa: E402
                 queue_details, sessions, store, wants)
from app.books import acquisition  # noqa: E402

check = harness.Check("request phases")
store.init()
HOUR = 3600
#: Words from the tools' own records that must never reach a row.
PRIVATE = ("secret", "private", "token", "GRP", "Release.Name", "%")


def fake_client(handler):
    """A client on a fake backend whose answers stream, as the real ones do."""
    def streamed(request):
        response = handler(request)
        return httpx.Response(response.status_code, headers=response.headers,
                              stream=httpx.ByteStream(response.content))
    return lambda address: httpx.Client(
        base_url=str(address), transport=httpx.MockTransport(streamed))


def leaks(value) -> list[str]:
    return [word for word in PRIVATE if word in str(value)]


def of(assessments, key) -> phases.Assessment:
    """One title's assessment, or an empty one: a title missing fails its check
    rather than ending the run."""
    return (assessments or {}).get(key, phases.Assessment("", ""))


# --- books, from Listenarr ---------------------------------------------------

BOOKS = [
    {"id": 1, "asin": "DOWN", "wanted": True, "monitored": True, "fileCount": 0},
    {"id": 2, "asin": "STUCK", "wanted": True, "monitored": True, "fileCount": 0},
    {"id": 3, "asin": "ADDING", "wanted": True, "monitored": True, "fileCount": 0},
    {"id": 4, "asin": "NOTHING", "wanted": True, "monitored": True, "fileCount": 0},
    {"id": 5, "asin": "BLOCKED", "wanted": True, "monitored": True, "fileCount": 0},
    {"id": 6, "asin": "FAILED", "wanted": True, "monitored": True, "fileCount": 0},
    {"id": 7, "asin": "MOVED", "wanted": True, "monitored": True, "fileCount": 0},
    {"id": 8, "asin": "IDLE", "wanted": False, "monitored": False, "fileCount": 0},
    {"id": 9, "asin": "RETRIED", "wanted": True, "monitored": True, "fileCount": 0},
    {"id": 10, "asin": "SOON", "wanted": True, "publishedDate": "2999-05-01"},
    {"id": 11, "asin": "ONDISK", "wanted": False, "monitored": True, "fileCount": 3},
]
DOWNLOADS = {
    "dl-1": {"id": "dl-1", "audiobookId": 1, "status": "Downloading",
             "startedAt": "2026-12-01T10:00:00", "downloadedSize": 1000,
             "progress": 12.5, "title": "Some.Release.Name-GRP",
             "finalPath": "/downloads/private/one"},
    "dl-2": {"id": "dl-2", "audiobookId": 2, "status": "Downloading",
             "startedAt": "2026-12-01T10:00:00", "downloadedSize": 5000,
             "progress": 37.5},
    "dl-3": {"id": "dl-3", "audiobookId": 3, "status": "ImportPending",
             "startedAt": "2026-12-01T10:00:00"},
    "dl-5": {"id": "dl-5", "audiobookId": 5, "status": "ImportBlocked",
             "startedAt": "2026-12-01T10:00:00",
             "importBlockReason": "/private/path?token=must-not-leak",
             "errorMessage": "secret error text"},
    "dl-6": {"id": "dl-6", "audiobookId": 6, "status": "Failed",
             "startedAt": "2026-12-01T10:00:00",
             "errorMessage": "the tracker said: secret error text"},
    "dl-7": {"id": "dl-7", "audiobookId": 7, "status": "Moved",
             "startedAt": "2026-12-01T10:00:00"},
    "dl-9a": {"id": "dl-9a", "audiobookId": 9, "status": "Failed",
              "startedAt": "2026-11-01T00:00:00"},
    "dl-9b": {"id": "dl-9b", "audiobookId": 9, "status": "Downloading",
              "startedAt": "2026-12-01T00:00:00", "downloadedSize": 10},
}
listenarr_reads = []


def listenarr(request):
    listenarr_reads.append(request.url.path)
    if request.url.path == "/api/v1/library":
        return httpx.Response(200, json=BOOKS)
    if request.url.path == "/api/v1/downloads":
        return httpx.Response(200, json=list(DOWNLOADS.values()))
    return httpx.Response(404)


acquisition._client = fake_client(listenarr)
# One reading of book 2's download, seven hours ago, at the amount it still has.
store.observe_downloads({"listenarr:dl-2": 5000}, time.time() - 7 * HOUR)

found = acquisition.assess_now()
check.equal({asin: entry.phase for asin, entry in (found or {}).items()}, {
    "DOWN": phases.DOWNLOADING, "STUCK": phases.STALLED,
    "ADDING": phases.IMPORTING, "NOTHING": phases.NOTHING_FOUND,
    "BLOCKED": phases.IMPORT_BLOCKED, "FAILED": phases.FAILED,
    "RETRIED": phases.DOWNLOADING, "SOON": phases.NOT_RELEASED,
    "ONDISK": phases.WAITING_FOR_LIBRARY,
}, "each book's phase, from its newest download; nothing for one moved "
   "without files or one nobody is looking for")
check.equal(of(found, "DOWN").sentence, "A copy was found and is downloading.",
            "a download seen for the first time is downloading, never stuck")
check.equal(of(found, "STUCK").sentence,
            "A copy was found, but its download has made no progress in over 6 hours.",
            "a download that has stood still for six hours is stuck, though "
            "Listenarr calls it downloading")
check.equal(of(found, "ADDING").sentence, "Downloaded. It is being added to the library.",
            "a finished download waiting to be put in place")
check.equal(of(found, "NOTHING").sentence,
            "No usable copy found yet. It is still being searched for.",
            "a wanted book with no download yet")
check.equal(of(found, "BLOCKED").sentence,
            "The download finished but could not be added to the library. "
            "A keyholder needs to check this download.",
            "the refused import keeps its sentence")
check.equal(of(found, "FAILED").sentence,
            "The download failed. This book has not reached the library.",
            "the failed download keeps its sentence")
check.equal(of(found, "SOON").sentence, "Not released yet. Its release date is 2999-05-01.",
            "an unreleased book keeps its sentence")
check.equal((of(found, "STUCK").download, of(found, "BLOCKED").download,
             of(found, "RETRIED").download),
            ("listenarr:dl-2", "listenarr:dl-5", "listenarr:dl-9b"),
            "each phase names the download it is about")
check.equal(leaks(found), [], "no backend text, path, release name, amount or percentage")
check.that(not any(str(amount) in entry.sentence for entry in (found or {}).values()
                   for amount in (1000, 5000, 12.5, 37.5)),
           "no amount is said")

again = acquisition.assess_now()
check.equal((of(again, "DOWN").phase, of(again, "STUCK").phase),
            (phases.DOWNLOADING, phases.STALLED),
            "a second look a moment later changes neither")

DOWNLOADS["dl-2"] = dict(DOWNLOADS["dl-2"], downloadedSize=5200)
check.equal(of(acquisition.assess_now(), "STUCK").phase, phases.DOWNLOADING,
            "a stuck download that moves again is downloading again")

# The setting decides how long is stuck, and says so.
store.observe_downloads({"listenarr:dl-2": 5300}, time.time() - 2 * HOUR)
DOWNLOADS["dl-2"] = dict(DOWNLOADS["dl-2"], downloadedSize=5300)
check.equal(of(acquisition.assess_now(), "STUCK").phase, phases.DOWNLOADING,
            "two hours still is not six")
config.REQUEST_STALLED_HOURS = 1
check.equal(of(acquisition.assess_now(), "STUCK").sentence,
            "A copy was found, but its download has made no progress in over 1 hour.",
            "an hour's setting says one hour")
config.REQUEST_STALLED_HOURS = 0
check.equal(of(acquisition.assess_now(), "STUCK").phase, phases.DOWNLOADING,
            "a setting of 0 never calls anything stuck")
config.REQUEST_STALLED_HOURS = 6

# The list's own path: a refresh behind the read, sentences only.
store.observe_downloads({"listenarr:dl-2": 5400}, time.time() - 7 * HOUR)
DOWNLOADS["dl-2"] = dict(DOWNLOADS["dl-2"], downloadedSize=5400)
acquisition._cache = None
worker = acquisition.warm()
worker.join(timeout=5)
rows = acquisition.enrich([{"asin": asin, "state": "on_its_way"}
                           for asin in ("DOWN", "STUCK", "NOTHING", "IDLE")])
check.equal({row["asin"]: row.get("detail") for row in rows}, {
    "DOWN": "A copy was found and is downloading.",
    "STUCK": "A copy was found, but its download has made no progress in over 6 hours.",
    "NOTHING": "No usable copy found yet. It is still being searched for.",
    "IDLE": None,
}, "the list's refresh says the same, stuck included")

# A database that cannot record progress costs only the stuck verdict.
observe = store.observe_downloads


def broken(amounts, now):
    raise store.sqlite3.OperationalError("database is locked")


store.observe_downloads = broken
try:
    hiccup = acquisition.assess_now()
except Exception as exc:  # noqa: BLE001 - raising is the defect here.
    hiccup = None
    check.that(False, f"a database hiccup raised {exc!r}")
finally:
    store.observe_downloads = observe
check.that(hiccup is not None, "a database hiccup does not lose the explanations")
check.equal((of(hiccup, "STUCK").phase, of(hiccup, "BLOCKED").phase),
            (phases.DOWNLOADING, phases.IMPORT_BLOCKED),
            "nothing is called stuck without a record of it standing still, "
            "and the rest are said as ever")

# --- films and series, from Radarr's and Sonarr's queues ------------------------

FILMS = [
    {"id": 1, "tmdbId": 101, "monitored": True, "isAvailable": True, "hasFile": False},
    {"id": 2, "tmdbId": 102, "monitored": True, "isAvailable": True, "hasFile": False},
    {"id": 3, "tmdbId": 103, "monitored": True, "isAvailable": True, "hasFile": False},
    {"id": 4, "tmdbId": 104, "monitored": True, "isAvailable": True, "hasFile": False},
    {"id": 5, "tmdbId": 105, "monitored": True, "isAvailable": True, "hasFile": False},
    {"id": 6, "tmdbId": 106, "monitored": True, "isAvailable": True, "hasFile": True},
    {"id": 7, "tmdbId": 107, "monitored": True, "isAvailable": False, "hasFile": False,
     "inCinemas": "2999-01-01T00:00:00Z", "digitalRelease": "2999-03-01T00:00:00Z"},
    {"id": 8, "tmdbId": 108, "monitored": True, "isAvailable": True, "hasFile": False},
    {"id": 9, "tmdbId": 109, "monitored": True, "isAvailable": True, "hasFile": False},
    {"id": 10, "tmdbId": 110, "monitored": False, "isAvailable": True, "hasFile": False},
    {"id": 11, "tmdbId": 111, "monitored": True, "isAvailable": True, "hasFile": False},
    {"id": 12, "tmdbId": 112, "monitored": True, "isAvailable": True, "hasFile": False},
    # Release stamps that are not dates, though each is ten characters or more.
    {"id": 13, "tmdbId": 113, "monitored": True, "isAvailable": False, "hasFile": False,
     "digitalRelease": "secret=/private", "physicalRelease": "2999-13-45T00:00:00Z"},
]


def queued(entry_id, owner, download, state, status, size=1000, left=500, **extra):
    entry = {"id": entry_id, "status": status, "trackedDownloadState": state,
             "trackedDownloadStatus": "warning" if state == "importBlocked" else "ok",
             "size": size, "sizeleft": left, "title": "Some.Release.Name-GRP",
             "outputPath": "/downloads/private/x", **owner, **extra}
    if download:
        entry["downloadId"] = download
    return entry


FILM_QUEUE = [
    queued(501, {"movieId": 1}, "R-A", "downloading", "downloading"),
    # A warning on the entry, about a download seen standing still for
    # seven hours.
    queued(502, {"movieId": 2}, "R-B", "downloading", "warning", left=900,
           errorMessage="The download is stalled with no connections"),
    queued(503, {"movieId": 3}, "R-C", "importBlocked", "completed", left=0,
           errorMessage="secret error text",
           statusMessages=[{"title": "x", "messages": ["secret /downloads/private"]}]),
    queued(504, {"movieId": 4}, "R-D", "failedPending", "failed",
           errorMessage="secret error text"),
    queued(505, {"movieId": 5}, "R-E", "importPending", "completed", left=0),
    queued(509, {"movieId": 9}, "R-I1", "downloading", "downloading"),
    queued(510, {"movieId": 9}, "R-I2", "importBlocked", "completed", left=0),
    # Found, and waiting out a delay before it starts: no download id yet.
    queued(511, {"movieId": 11}, "", "downloading", "delay", left=1000),
    # The same warning, about a download first seen now.
    queued(512, {"movieId": 12}, "R-L", "downloading", "warning", left=700),
]
SHOWS = [
    {"id": 21, "tvdbId": 201, "monitored": True, "status": "continuing",
     "statistics": {"episodeFileCount": 3, "episodeCount": 10}},
    {"id": 22, "tvdbId": 202, "monitored": True, "status": "continuing",
     "statistics": {"episodeFileCount": 5, "episodeCount": 10}},
    {"id": 23, "tvdbId": 203, "monitored": True, "status": "ended",
     "statistics": {"episodeFileCount": 10, "episodeCount": 10}},
    {"id": 24, "tvdbId": 204, "monitored": True, "status": "continuing",
     "statistics": {"episodeFileCount": 0, "episodeCount": 8}},
    {"id": 25, "tvdbId": 205, "monitored": True, "status": "upcoming",
     "statistics": {"episodeFileCount": 0, "episodeCount": 0}},
]
SHOW_QUEUE = [
    # One release holding two episodes, refused; a third episode downloading.
    queued(601, {"seriesId": 21, "episodeId": 9001}, "S-PACK", "importBlocked",
           "completed", left=0, errorMessage="secret error text"),
    queued(602, {"seriesId": 21, "episodeId": 9002}, "S-PACK", "importBlocked",
           "completed", left=0, errorMessage="secret error text"),
    queued(603, {"seriesId": 21, "episodeId": 9003}, "S-ONE", "downloading",
           "downloading"),
    queued(604, {"seriesId": 24, "episodeId": 9101}, "S-TWO", "downloading",
           "downloading", size=100, left=50),
]
arr_reads = []
answers = {"radarr.invalid": 200, "sonarr.invalid": 200}


def arrs(request):
    host, path = request.url.host, request.url.path
    arr_reads.append((host, path))
    if answers[host] != 200:
        return httpx.Response(answers[host])
    if path == "/api/v3/queue/details":
        return httpx.Response(200, json=FILM_QUEUE if host == "radarr.invalid" else SHOW_QUEUE)
    if path == "/api/v3/movie":
        return httpx.Response(200, json=FILMS)
    if path == "/api/v3/series":
        return httpx.Response(200, json=SHOWS)
    return httpx.Response(404)


queue_details._client = lambda tool: fake_client(arrs)(tool.url.rstrip("/") + "/api/v3")
store.observe_downloads({"movie:R-B": 100}, time.time() - 7 * HOUR)

films = queue_details.assess_now("movie")
check.equal({key: entry.phase for key, entry in (films or {}).items()}, {
    "tmdb:101": phases.DOWNLOADING, "tmdb:102": phases.STALLED,
    "tmdb:103": phases.IMPORT_BLOCKED, "tmdb:104": phases.FAILED,
    "tmdb:105": phases.IMPORTING, "tmdb:106": phases.WAITING_FOR_LIBRARY,
    "tmdb:107": phases.NOT_RELEASED, "tmdb:108": phases.NOTHING_FOUND,
    "tmdb:109": phases.IMPORT_BLOCKED, "tmdb:111": phases.DOWNLOADING,
    "tmdb:112": phases.DOWNLOADING, "tmdb:113": phases.NOT_RELEASED,
}, "each film's phase, by its own id, whoever added it to Radarr; nothing "
   "for one nobody is looking for")
check.equal(of(films, "tmdb:113").sentence, "Not out on digital or disc yet.",
            "a release stamp that is not a real date is left out, never read out")
check.equal({key: films[key].sentence for key in ("tmdb:101", "tmdb:102", "tmdb:103",
                                                  "tmdb:104", "tmdb:105", "tmdb:106",
                                                  "tmdb:107", "tmdb:108", "tmdb:111")}, {
    "tmdb:101": "A copy was found and is downloading.",
    "tmdb:102": "A copy was found, but its download has made no progress in over 6 hours.",
    "tmdb:103": ("The download finished but could not be added to the library. "
                 "A keyholder needs to check this download."),
    "tmdb:104": "The download failed. It has not reached the library.",
    "tmdb:105": "Downloaded. It is being added to the library.",
    "tmdb:106": "Downloaded. Waiting for it to appear in the library.",
    "tmdb:107": "Not out on digital or disc yet. It is due on 2999-03-01.",
    "tmdb:108": ("No usable copy found yet. A new release is picked up as soon "
                 "as one appears."),
    "tmdb:111": "A copy was found and will download shortly.",
}, "what each film's row says")
check.equal(of(films, "tmdb:109").download, "movie:R-I2",
            "a film with two downloads speaks of the worse one")
check.equal(of(films, "tmdb:111").download, "movie-queue:511",
            "an entry with no download id is still one download of its own")
check.equal(of(films, "tmdb:112").phase, phases.DOWNLOADING,
            "a warning on a download first seen now does not make it stuck")
check.equal(leaks(films), [], "no backend text, path or release name for films")

shows = queue_details.assess_now("series")
check.equal({key: (entry.phase, entry.sentence) for key, entry in (shows or {}).items()}, {
    "tvdb:201": (phases.IMPORT_BLOCKED,
                 "2 episodes finished downloading but could not be added to the "
                 "library. A keyholder needs to check them."),
    "tvdb:202": (phases.NOTHING_FOUND,
                 "No usable copy of the missing episodes found yet. A new release "
                 "is picked up as soon as one appears."),
    "tvdb:203": (phases.WAITING_FOR_LIBRARY,
                 "The episodes out so far are downloaded. Waiting for them to "
                 "appear in the library."),
    "tvdb:204": (phases.DOWNLOADING, "1 episode was found and is downloading."),
    "tvdb:205": (phases.NOT_RELEASED, "No episodes are out yet."),
}, "each series says it of its episodes, the worst first")
check.equal(of(shows, "tvdb:201").download, "series:S-PACK",
            "the two refused episodes are one download")
check.equal(leaks(shows), [], "no backend text, path or release name for series")

# --- the list: cached, refreshed behind the read, never waited for ---------------

LIST = [
    {"itemKey": "tmdb:101", "medium": "movie", "state": "on_its_way"},
    {"itemKey": "tmdb:103", "medium": "movie", "state": "still_looking"},
    {"itemKey": "tmdb:106", "medium": "movie", "state": "in_library"},
    {"itemKey": "tmdb:999", "medium": "movie", "state": "on_its_way"},
    {"itemKey": "tvdb:201", "medium": "series", "state": "on_its_way"},
    {"itemKey": "job:1", "medium": "music", "state": "on_its_way", "detail": "buskarr's own"},
]
entered, release = threading.Event(), threading.Event()


def slow(request):
    entered.set()
    assert release.wait(timeout=5), "the test never released the fake backend"
    return arrs(request)


queue_details._cache.clear()
queue_details._client = lambda tool: fake_client(slow)(tool.url.rstrip("/") + "/api/v3")
try:
    started = time.monotonic()
    cold = queue_details.enrich(LIST)
    check.that(time.monotonic() - started < 0.5, "a cold list read does not wait for the queues")
    check.equal(cold, LIST, "and goes out as it was")
    check.that(entered.wait(timeout=2), "a refresh started behind it")
    started = time.monotonic()
    queue_details.enrich(LIST)
    check.that(time.monotonic() - started < 0.5,
               "nor does a second read while the refresh is still waiting")
finally:
    release.set()
    for worker in list(queue_details._refreshing.values()):
        worker.join(timeout=5)

warm = {row["itemKey"]: row.get("detail") for row in queue_details.enrich(LIST)}
check.equal(warm, {
    "tmdb:101": "A copy was found and is downloading.",
    "tmdb:103": ("The download finished but could not be added to the library. "
                 "A keyholder needs to check this download."),
    "tmdb:106": None,
    "tmdb:999": None,
    "tvdb:201": ("2 episodes finished downloading but could not be added to the "
                 "library. A keyholder needs to check them."),
    "job:1": "buskarr's own",
}, "the next read says where each waiting one is; nothing for one that arrived, "
   "one the tool does not have, or another medium's own word")
reads = len(arr_reads)
queue_details.enrich(LIST)
check.equal(len(arr_reads), reads, "a read within the minute reuses the snapshot")

# Both of the app's lists carry it.
user = jellyfin.User(id="u-viewer", name="viewer", is_admin=False)
reading = wants.states
wants.states = lambda *args, **kwargs: [dict(row) for row in LIST[:2]]
media.available = lambda: {}
media._registry = {}
media._registry_built_at = time.monotonic()
media._registry_settled = True
# The page's navigation asks which libraries exist.
jellyfin.library_ids = lambda medium: []
try:
    shared = api.get_requests(user=user, held_asks=False)["requests"]
    check.equal([row.get("detail") for row in shared], [warm["tmdb:101"], warm["tmdb:103"]],
                "the API's request list says it")
    jellyfin.credential_rejected = lambda force=True: False
    jellyfin.user_from_token = lambda token: user
    page = TestClient(main.app, raise_server_exceptions=False, follow_redirects=False)
    page.cookies.set(sessions.COOKIE_NAME, sessions.issue("a-token", user.id))
    html = page.get("/").text
    check.that("could not be added to the library" in html,
               "and so does the page's")
finally:
    wants.states = reading

# A tool that fails, or answers too much, costs the list its detail only.
queue_details._cache.clear()
answers["radarr.invalid"] = 503
check.equal(queue_details.assess_now("movie"), None, "a failing Radarr has no phases")
for worker in [queue_details.warm("movie")]:
    if worker:
        worker.join(timeout=5)
check.equal(queue_details.enrich(LIST[:1]), LIST[:1], "and its rows go out as they are")
answers["radarr.invalid"] = 200
queue_details._cache.clear()
queue_details._MAX_BYTES = 8
check.equal(queue_details.assess_now("movie"), None,
            "an answer past the size cap is refused before it is parsed")
queue_details._MAX_BYTES = 16 * 1024 * 1024

harness.cleanup()
raise SystemExit(check.report())
