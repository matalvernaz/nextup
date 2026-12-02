"""People who turned notices on are told when a download for them goes wrong.

2026-12-02, asked for by Matt: a download that failed, one the library
refused, and one that has stood still for hours each sat quietly on the list
until somebody looked. Now they are said, once ("If the status is the same, I
don't need to know again", Matt on alerts, 2026-11-02). Once per kind of
trouble per request, remembered across a restart, and not said again because
a queue entry dropped out of one read and came back, or because the next
download ran into the same trouble.
Never for an account that did not turn notices on, never for a row of an
imported list, and many at once are one notice.
"""
import importlib
import threading
import time

import httpx

import harness

harness.setup(
    RADARR_URL="http://radarr.invalid", RADARR_API_KEY="k",
    RADARR_QUALITY_PROFILE_ID="4",
    SONARR_URL="http://sonarr.invalid", SONARR_API_KEY="k",
    SONARR_QUALITY_PROFILE_ID="4",
    LISTENARR_URL="http://listenarr.invalid", REQUEST_NOTICES="on",
    JELLYFIN_USER="",
)

from app import jellyfin, notices, phases, queue_details, store  # noqa: E402
from app.books import acquisition  # noqa: E402

check = harness.Check("trouble notices")
store.init()

KID = jellyfin.User(id="u-kid", name="Kid", is_admin=False)
QUIET = jellyfin.User(id="u-quiet", name="Quiet", is_admin=False)

delivered: list[tuple[str, dict]] = []
jellyfin.notify_user = lambda user_id, payload: (
    delivered.append((user_id, payload)) or {"Sent": 1, "Failed": 0, "Dropped": 0})


def told(user):
    for thread in threading.enumerate():
        if thread.name == "request-notice":
            thread.join(5)
    said = [(payload["Title"], payload["Body"]) for user_id, payload in delivered
            if user_id == user.key]
    delivered.clear()
    return said


#: What each tool says now, by medium; None for a tool that cannot be read.
NOW: dict[str, dict | None] = {"book": {}, "movie": {}, "series": {}}
real_queue_phases = queue_details.assess_now
acquisition.assess_now = lambda: NOW["book"]
queue_details.assess_now = lambda medium: NOW.get(medium)


def failed(download):
    return phases.assessed(phases.FAILED, download=download)


def ask(user, medium, key, title, **extra):
    store.record(user.key, medium, key, medium, title, "", 1, "", **extra)


notices.set_wanted(KID.key, True)
ask(KID, "movie", "tmdb:1", "Film One")

# --- said once ------------------------------------------------------------------

NOW["movie"] = {"tmdb:1": failed("movie:d1")}
check.equal(notices.check_troubles(), 1, "one trouble told")
said = told(KID)
check.equal(said, [("Download failed",
                    "Film One: The download failed. It has not reached the library.")],
            "a failed download is said, with what it means")
payload = next((payload for _, payload in delivered), None)
check.equal(notices.check_troubles(), 0, "the next pass finds nothing new")
check.equal(told(KID), [], "and says nothing")

# What a tap opens: the request list, as for an arrival.
ask(KID, "movie", "tmdb:7", "Film Seven")
NOW["movie"]["tmdb:7"] = failed("movie:d7")
captured = []
jellyfin.notify_user = lambda user_id, payload: (
    captured.append(payload) or {"Sent": 1, "Failed": 0, "Dropped": 0})
notices.check_troubles()
told(KID)
check.equal([(payload["Kind"], payload["Data"]) for payload in captured],
            [("requests", {"medium": "movie", "itemKey": "tmdb:7"})],
            "a trouble notice opens the request list at the request")
jellyfin.notify_user = lambda user_id, payload: (
    delivered.append((user_id, payload)) or {"Sent": 1, "Failed": 0, "Dropped": 0})

# A restart keeps what was said.
check.that(("movie", "tmdb:1", phases.FAILED) in store.troubles_told(KID.key),
           "what was told is in the database")
importlib.reload(notices)
notices.check_troubles()
check.equal(told(KID), [], "a fresh process on the same database says nothing again")

# --- the same trouble, read again, is not news -----------------------------------

NOW["movie"] = {"tmdb:7": failed("movie:d7")}
notices.check_troubles()
NOW["movie"]["tmdb:1"] = phases.assessed(phases.NOTHING_FOUND)
notices.check_troubles()
NOW["movie"]["tmdb:1"] = failed("movie:d1")
notices.check_troubles()
check.equal(told(KID), [], "a queue entry that drops out of a read and comes back is "
                           "not said again")

NOW["movie"]["tmdb:1"] = failed("movie:d2")
notices.check_troubles()
check.equal(told(KID), [], "the same trouble with the next download is not said again: a "
                           "title failing at every retry is one notice")

ask(KID, "movie", "tmdb:2", "Film Two")
NOW["movie"]["tmdb:2"] = phases.assessed(phases.STALLED, download="movie:d3")
notices.check_troubles()
check.equal(told(KID), [("Download stuck",
                         "Film Two: A copy was found, but its download has made no "
                         "progress in over 6 hours.")],
            "a download standing still is said")
NOW["movie"]["tmdb:2"] = phases.assessed(phases.DOWNLOADING, download="movie:d3")
notices.check_troubles()
NOW["movie"]["tmdb:2"] = phases.assessed(phases.STALLED, download="movie:d3")
notices.check_troubles()
check.equal(told(KID), [], "a stuck download that twitches and stops again is not "
                           "said twice")
NOW["movie"]["tmdb:2"] = phases.assessed(
    phases.IMPORT_BLOCKED, download="movie:d3",
    sentence=phases.SENTENCES[phases.IMPORT_BLOCKED])
notices.check_troubles()
check.equal(told(KID), [("Download needs a look",
                         "Film Two: The download finished but could not be added to "
                         "the library. A keyholder needs to check this download.")],
            "another trouble with the same download is news")

# Not knowing is not a change.
NOW["movie"] = None
check.equal(notices.check_troubles(), 0, "a tool that cannot be read tells nothing")
NOW["movie"] = {"tmdb:1": failed("movie:d2"),
                "tmdb:2": phases.assessed(phases.IMPORT_BLOCKED, download="movie:d3")}
notices.check_troubles()
check.equal(told(KID), [], "and forgets nothing, so its return says nothing again")

# --- who is told -----------------------------------------------------------------

ask(QUIET, "movie", "tmdb:3", "Film Three")
NOW["movie"]["tmdb:3"] = failed("movie:d4")
notices.check_troubles()
check.equal(told(QUIET), [], "nobody who did not turn notices on")
check.equal(store.troubles_told(QUIET.key), set(),
            "and nothing is remembered as told to them")

ask(KID, "movie", "tmdb:9", "Imported Film", allowance=store.IMPORT_POOL)
NOW["movie"]["tmdb:9"] = failed("movie:d9")
notices.check_troubles()
check.equal(told(KID), [], "not a row of an imported list")

# --- many at once are one notice --------------------------------------------------

books = [("B1", "Book One"), ("B2", "Book Two"), ("B3", "Book Three"),
         ("B4", "Book Four"), ("B5", "Book Five")]
for asin, title in books:
    ask(KID, "book", asin, title)
NOW["book"] = {asin: failed(f"listenarr:{asin}") for asin, _ in books}
check.equal(notices.check_troubles(), 5, "five troubles told")
check.equal(told(KID), [("Downloads need a look",
                         "5 things you asked for ran into trouble: Book One, Book Two, "
                         "Book Three and 2 more. Your request list says what happened "
                         "to each.")],
            "in one notice")
notices.check_troubles()
check.equal(told(KID), [], "and each of them only once")

# --- a notice Jellyfin will not send now is put off, not lost ---------------------

ask(KID, "series", "tvdb:5", "Show Five")
NOW["series"] = {"tvdb:5": failed("series:d5")}
notices._unavailable_until = time.monotonic() + 3600
check.equal(notices.check_troubles(), 0, "nothing goes out while Jellyfin cannot send")
notices._unavailable_until = 0.0
notices.check_troubles()
check.equal(told(KID), [("Download failed",
                         "Show Five: The download failed. It has not reached the library.")],
            "and the next pass that can, says it")

# --- a notice that reached no phone is tried again ---------------------------------
# Remembered as told only once Jellyfin has taken it. A send that fails for real
# -- Jellyfin unable to send at all, not answering, or every phone failing this
# time -- leaves the trouble for the next pass. An answer that says nothing failed
# is done with: sending again one that may well have landed would say it every pass.

attempts: list[str] = []


def answering(*answers):
    """Jellyfin, answering the next sends in turn with counts or an error, then taking them."""
    queued = list(answers)

    def notify_user(user_id, payload):
        attempts.append(payload["Body"])
        answer = queued.pop(0) if queued else {"Sent": 1, "Failed": 0, "Dropped": 0}
        if isinstance(answer, Exception):
            raise answer
        return answer
    return notify_user


def sent_since(mark):
    for thread in threading.enumerate():
        if thread.name == "request-notice":
            thread.join(5)
    return attempts[mark:]


def trouble(n):
    ask(KID, "series", f"tvdb:{n}", f"Show {n}")
    NOW["series"][f"tvdb:{n}"] = failed(f"series:d{n}")
    return ("series", f"tvdb:{n}", phases.FAILED)


EVERY_PHONE_FAILED = {"Sent": 0, "Failed": 1, "Dropped": 0}
SHOW_FAILED = "The download failed. It has not reached the library."

fact = trouble(60)
mark = len(attempts)
jellyfin.notify_user = answering(EVERY_PHONE_FAILED)
check.equal(notices.check_troubles(), 0, "a notice no phone took is not counted as told")
sent_since(mark)
check.that(fact not in store.troubles_told(KID.key), "nor remembered as told")
check.equal(notices.check_troubles(), 1, "so the next pass tries it again")
notices.check_troubles()
check.equal(sent_since(mark), [f"Show 60: {SHOW_FAILED}"] * 2,
            "and once a phone has it, it is not sent again")

trouble(61)
mark = len(attempts)
jellyfin.notify_user = answering(jellyfin.JellyfinUnavailable("Jellyfin did not answer"))
check.equal(notices.check_troubles(), 0, "a notice Jellyfin did not answer for is not told")
sent_since(mark)
check.equal(notices.check_troubles(), 1, "and the next pass tries it again")

trouble(62)
mark = len(attempts)
jellyfin.notify_user = answering(jellyfin.PushUnavailable("its sending key cannot be read"))
check.equal(notices.check_troubles(), 0,
            "a notice Jellyfin says it cannot send is not told, on the first try as after")
sent_since(mark)
check.equal(notices.check_troubles(), 0, "nor tried again in the hour after")
check.equal(len(sent_since(mark)), 1, "which sends nothing")
notices._unavailable_until = 0.0
check.equal(notices.check_troubles(), 1, "and the first pass after the hour tells it")

for n, answer, what in ((63, {}, "an answer with no counts"),
                        (64, {"Sent": 0, "Failed": 0, "Dropped": 0}, "an account with no phone"),
                        (65, {"Sent": 0, "Failed": 0, "Dropped": 1},
                         "a phone whose token Apple refused for good"),
                        (66, LookupError("Jellyfin has no account u-kid"),
                         "an account Jellyfin does not have")):
    trouble(n)
    mark = len(attempts)
    jellyfin.notify_user = answering(answer)
    notices.check_troubles()
    sent_since(mark)
    notices.check_troubles()
    check.equal(len(sent_since(mark)), 1,
                f"{what} is done with: tried once, not again every pass")

for n in range(70, 74):
    trouble(n)
mark = len(attempts)
jellyfin.notify_user = answering(EVERY_PHONE_FAILED)
check.equal(notices.check_troubles(), 0, "four at once that reached no phone are none of them told")
sent_since(mark)
check.equal(notices.check_troubles(), 4, "the next pass tells all four")
check.equal([body.split(":")[0] for body in sent_since(mark)],
            ["4 things you asked for ran into trouble"] * 2,
            "in one notice, sent again whole")
jellyfin.notify_user = lambda user_id, payload: (
    delivered.append((user_id, payload)) or {"Sent": 1, "Failed": 0, "Dropped": 0})

# --- a request that stops waiting takes its record with it -------------------------

store.mark_arrived(KID.key, "movie", {"tmdb:1"})
store.forget(KID.key, "movie", "tmdb:2")
notices.check_troubles()
check.equal({entry[1] for entry in store.troubles_told(KID.key)} & {"tmdb:1", "tmdb:2"},
            set(), "an arrived or cancelled request's troubles are forgotten")

# --- from a real queue, nothing of the tool's own words reaches the phone ----------

ask(KID, "movie", "tmdb:55", "Film Fifty-Five")
queue_details.assess_now = real_queue_phases
NOW["movie"] = None
FILMS = [{"id": 55, "tmdbId": 55, "monitored": True, "isAvailable": True, "hasFile": False}]
QUEUE = [{"id": 900, "movieId": 55, "downloadId": "ABCDEF", "status": "completed",
          "trackedDownloadState": "importBlocked", "trackedDownloadStatus": "warning",
          "size": 100, "sizeleft": 0, "title": "Film.Fifty.Five.Release-GRP",
          "outputPath": "/downloads/private/fifty-five",
          "errorMessage": "secret error text",
          "statusMessages": [{"title": "x", "messages": ["secret: token=abc"]}]}]


def radarr(request):
    if request.url.host != "radarr.invalid":
        response = httpx.Response(503)
    elif request.url.path == "/api/v3/queue/details":
        response = httpx.Response(200, json=QUEUE)
    elif request.url.path == "/api/v3/movie":
        response = httpx.Response(200, json=FILMS)
    else:
        response = httpx.Response(404)
    # Streamed, as the real answers are.
    return httpx.Response(response.status_code, headers=response.headers,
                          stream=httpx.ByteStream(response.content))


queue_details._client = lambda tool: httpx.Client(
    base_url=tool.url.rstrip("/") + "/api/v3", transport=httpx.MockTransport(radarr))
captured.clear()
jellyfin.notify_user = lambda user_id, payload: (
    captured.append(payload) or {"Sent": 1, "Failed": 0, "Dropped": 0})
notices.check_troubles()
told(KID)
check.equal([payload["Body"] for payload in captured],
            ["Film Fifty-Five: The download finished but could not be added to the "
             "library. A keyholder needs to check this download."],
            "a refused import read from Radarr is said in the list's own words")
check.equal([word for word in ("secret", "private", "token", "GRP", "Release", "ABCDEF")
             if word in str(captured)], [],
            "and nothing Radarr wrote goes with it, nor its id for the download")

# --- the regular pass looks for troubles after arrivals ----------------------------


class Stop(Exception):
    pass


class Clock:
    """The loop's clock: its first sleep returns, its second ends the test."""

    def __init__(self):
        self.sleeps = 0

    def sleep(self, seconds):
        self.sleeps += 1
        if self.sleeps > 1:
            raise Stop

    def __getattr__(self, name):
        return getattr(time, name)


order = []


def arrivals_fail():
    order.append(("arrivals", notices._pass_lock.locked()))
    raise RuntimeError("something nobody foresaw")


notices.check_arrivals = arrivals_fail
notices.check_troubles = lambda: order.append(("troubles", notices._pass_lock.locked()))
notices.time = Clock()
try:
    notices._arrivals_loop()
except Stop:
    pass
finally:
    notices.time = time
check.equal(order, [("arrivals", True), ("troubles", True)],
            "each regular pass looks for troubles after arrivals, under the one "
            "lock, even when the arrivals look fails")

harness.cleanup()
raise SystemExit(check.report())
