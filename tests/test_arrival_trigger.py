"""An arrival is told a minute or two after it lands, not at the next regular pass.

Matt, 2026-12-02, wanting "a more live updating thing" than checking. The
regular pass reads everybody's lists every quarter of an hour, against library
indexes that are themselves kept for a quarter of an hour, so an arrival could
take half an hour to be told. Now Jellyfin's item counts are compared every
minute -- two small reads -- and a medium whose count moved is looked at once
it holds still, against an index read there and then. Jellyfin still decides
what has arrived, and the regular pass stays as the fallback.

Through the real library indexes and their caches, with only Jellyfin's
answers made up: a quick look that read the cached index would find nothing,
and the count would never move again to make it look twice.
"""
import threading
import time

import httpx

import harness

harness.setup(
    RADARR_URL="http://radarr.invalid", RADARR_API_KEY="k",
    RADARR_QUALITY_PROFILE_ID="4", MOVIE_DAILY_CAP="20", BOOK_DAILY_CAP="5",
    REQUEST_NOTICES="on", JELLYFIN_USER="",
    LISTENARR_URL="http://listenarr.invalid",
)

from app import buskarr, config, jellyfin, media, notices, store, wants  # noqa: E402
from app.books import stamp  # noqa: E402
from app.books import store as book_store  # noqa: E402
from app.books import wants as book_wants  # noqa: E402

check = harness.Check("arrival trigger")
store.init()

KID = jellyfin.User(id="u-kid", name="Kid", is_admin=False)
account_reads = []
#: What each of Jellyfin's reads past the counts raises, where it fails.
FAULT: dict[str, Exception | None] = {"accounts": None, "index": None, "books": None}


def accounts():
    account_reads.append(1)
    if FAULT["accounts"]:
        raise FAULT["accounts"]
    return [KID]


jellyfin.accounts = accounts
REGISTRY = {
    media.MOVIE: media.Medium(media.MOVIE, "Films", ("movie",), 20, ("lib-movies",)),
    media.BOOK: media.Medium(media.BOOK, "Books", ("book", "series"), 5, ("lib-books",)),
    media.MUSIC: media.Medium(media.MUSIC, "Music", buskarr.UNITS, 3, ("lib-music",)),
}
media.available = lambda: dict(REGISTRY)
media.get = lambda medium: REGISTRY.get(medium)
media.episode_counts = lambda provider_ids: {}
stamp.soon = lambda rows: None
book_wants._stop_looking = lambda asins: None

# Jellyfin, as the film index, the book listing and the counts read it.
LIBRARY = {"movies": set(), "books": []}
index_reads, book_reads, count_reads = [], [], []
jellyfin_down = {"now": False}


def owned_index():
    index_reads.append(1)
    if FAULT["index"]:
        raise FAULT["index"]
    return jellyfin.Owned(movie_tmdb=frozenset(LIBRARY["movies"]))


def books(uid):
    book_reads.append(uid)
    if FAULT["books"]:
        raise FAULT["books"]
    return [dict(item) for item in LIBRARY["books"]]


COUNTS = {"movie": 10, "series": 100, "music": 50, "book": 5}


def library_counts():
    count_reads.append(1)
    if jellyfin_down["now"]:
        raise jellyfin.JellyfinUnavailable("Jellyfin is not answering")
    return dict(COUNTS)


# The counts as Jellyfin gives them, before the stand-in below takes over.
answers = {"/Items/Counts": {"MovieCount": 312, "SeriesCount": 87, "EpisodeCount": 9021,
                             "SongCount": 2210, "AlbumCount": 640, "BookCount": 0},
           "/Items": {"Items": [], "TotalRecordCount": 1507}}
asked = []


def jellyfin_answers(request):
    asked.append((request.url.path, dict(request.url.params)))
    if request.url.path not in answers:
        return httpx.Response(503)
    return httpx.Response(200, json=answers[request.url.path])


real_client = jellyfin._client
jellyfin._client = lambda timeout=None: httpx.Client(
    base_url="http://jellyfin.invalid", transport=httpx.MockTransport(jellyfin_answers))
check.equal(jellyfin.library_counts(),
            {"movie": 312, "series": 9021, "music": 2210, "book": 1507},
            "films, episodes, songs and audiobooks, from two small reads")
check.equal(asked[1][1].get("limit"), "0", "the audiobook read asks for no items, only the count")
answers.pop("/Items")
check.raises(jellyfin.JellyfinUnavailable, jellyfin.library_counts,
             "a read that fails is Jellyfin not answering, never a count of zero")
jellyfin._client = real_client

jellyfin.owned_index = owned_index
jellyfin.books = books
jellyfin.library_counts = library_counts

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


notices.set_wanted(KID.key, True)

# --- a film lands ---------------------------------------------------------------

store.record(KID.key, media.MOVIE, "tmdb:1", "movie", "Film One", "2001", 1, "")
book_store.record_request(KID.key, "B1", "Book One", authors=["An Author"])
wants.states(KID)
check.equal(told(KID), [], "nothing has arrived yet")
check.equal(notices._trigger_tick(0), [], "the first tick only remembers the counts")

LIBRARY["movies"].add("1")
COUNTS["movie"] = 11
notices.check_arrivals()
check.equal(told(KID), [], "the regular pass, reading the index the list cached a "
                           "moment ago, does not see it yet")
check.equal(notices._trigger_tick(60), [],
            "a count that moved waits a tick, for Jellyfin to say what arrived")
check.equal(notices._trigger_tick(120), [media.MOVIE],
            "and once it holds still, films are looked at")
check.equal(told(KID), [("Ready to watch", "Film One is in the library.")],
            "against a fresh index, so the arrival is told now")

# --- a book lands ----------------------------------------------------------------

LIBRARY["books"].append({"Id": "jf-b1", "Name": "Book One",
                         "ProviderIds": {"Audible": "B1"},
                         "People": [{"Name": "An Author", "Type": "Author"}]})
COUNTS["book"] = 6
check.equal(notices._trigger_tick(180), [], "a new book waits its tick too")
reads = len(book_reads)
check.equal(notices._trigger_tick(240), [media.BOOK], "then books are looked at")
check.equal(len(book_reads), reads + 1, "with the account's library listed afresh")
check.equal(told(KID), [("Ready to listen", "Book One is in the library.")],
            "and the book is told")

# --- nothing moved, or nobody waiting: nothing is read past the counts --------------

reads = (len(index_reads), len(book_reads), len(account_reads))
check.equal(notices._trigger_tick(300), [], "counts that hold still start no look")
COUNTS["music"] = 51
notices._trigger_tick(360)
check.equal(notices._trigger_tick(420), [media.MUSIC], "a moved music count is looked at")
check.equal((len(index_reads), len(book_reads), len(account_reads)), reads,
            "but with nobody waiting on music, nothing is read for it")

# --- a library that keeps changing is looked at as it goes, and once after ----------

store.record(KID.key, media.MOVIE, "tmdb:2", "movie", "Film Two", "2002", 1, "")
looked = []
for tick in range(480, 840, 60):
    COUNTS["movie"] += 1
    if notices._trigger_tick(tick):
        looked.append(tick)
if notices._trigger_tick(840):
    looked.append(840)
check.equal(looked, [780, 840],
            "every five minutes while it keeps changing, and once more when it stops")

# --- Jellyfin not answering costs a tick, not the change ----------------------------

jellyfin_down["now"] = True
COUNTS["movie"] += 1
check.equal(notices._trigger_tick(900), [], "no counts, no look")
jellyfin_down["now"] = False
notices._trigger_tick(960)
check.equal(notices._trigger_tick(1020), [media.MOVIE],
            "the change is still seen against the last counts read")

# --- nobody wants notices: not even the counts are read ------------------------------

notices.set_wanted(KID.key, False)
reads = len(count_reads)
notices._trigger_tick(1080)
check.equal(len(count_reads), reads, "nobody to tell, nothing read")
notices.set_wanted(KID.key, True)

# --- a quick look waits for a regular pass in progress -------------------------------

notices._trigger_tick(1140)
COUNTS["movie"] += 1
notices._trigger_tick(1200)
result = []
notices._pass_lock.acquire()
worker = threading.Thread(target=lambda: result.append(notices._trigger_tick(1260)))
worker.start()
time.sleep(0.3)
check.that(worker.is_alive() and not result,
           "it waits rather than settling the same arrival alongside")
notices._pass_lock.release()
worker.join(5)
check.equal(result, [[media.MOVIE]], "and looks once the pass is done")

# --- a look Jellyfin cuts short is tried again at the next tick ----------------------
# The counts can answer while the reads after them cannot. A look that could not
# read the accounts, the film index or an account's books keeps its medium for the
# next tick, whether or not the count moves again. The film index kept for list
# reads is no stand-in: it predates the arrival, so a look against it finds nothing.

DOWN = jellyfin.JellyfinUnavailable("Jellyfin is not answering")


def lands_while(fault, medium, tick, arrive):
    """Something arrives; the look after its count settles finds `fault` down."""
    arrive()
    COUNTS[medium] += 1
    notices._trigger_tick(tick)
    FAULT[fault] = DOWN
    looked = notices._trigger_tick(tick + 60)
    said = told(KID)
    FAULT[fault] = None
    return looked, said


def film(n, title):
    store.record(KID.key, media.MOVIE, f"tmdb:{n}", "movie", title, "2003", 1, "")
    LIBRARY["movies"].add(str(n))


looked, said = lands_while("index", media.MOVIE, 1320, lambda: film(3, "Film Three"))
check.equal((looked, said), ([media.MOVIE], []),
            "a look that could not read the film index tells nothing")
check.equal(notices._trigger_tick(1440), [media.MOVIE],
            "and the next tick looks again, though the count has not moved since")
check.equal(told(KID), [("Ready to watch", "Film Three is in the library.")],
            "against a fresh index, so the film is told")
check.equal(notices._trigger_tick(1500), [], "and then it is done with")

looked, said = lands_while("accounts", media.MOVIE, 1560, lambda: film(4, "Film Four"))
check.equal((looked, said), ([media.MOVIE], []),
            "a look that could not read the accounts tells nothing")
check.equal(notices._trigger_tick(1680), [media.MOVIE], "and is tried again too")
check.equal(told(KID), [("Ready to watch", "Film Four is in the library.")],
            "which tells the film")


def book_two():
    book_store.record_request(KID.key, "B2", "Book Two", authors=["An Author"])
    LIBRARY["books"].append({"Id": "jf-b2", "Name": "Book Two",
                             "ProviderIds": {"Audible": "B2"},
                             "People": [{"Name": "An Author", "Type": "Author"}]})


looked, said = lands_while("books", media.BOOK, 1740, book_two)
check.equal((looked, said), ([media.BOOK], []),
            "a look that could not list the account's books tells nothing")
check.equal(notices._trigger_tick(1860), [media.BOOK], "and is tried again too")
check.equal(told(KID), [("Ready to listen", "Book Two is in the library.")],
            "which tells the book")

# Something nobody foresaw is not tried every minute: the loop logs it once and
# the regular pass still looks.
COUNTS["movie"] += 1
notices._trigger_tick(1920)
FAULT["index"] = RuntimeError("something nobody foresaw")
check.raises(RuntimeError, lambda: notices._trigger_tick(1980),
             "an unforeseen fault in a look reaches the loop, which logs it")
FAULT["index"] = None
check.equal(notices._trigger_tick(2040), [], "and the medium is not looked at again for it")

# --- started with the regular pass, unless switched off ------------------------------


def triggers():
    return sum(1 for thread in threading.enumerate()
               if thread.name == "request-arrival-trigger")


notices.watch()
check.equal(triggers(), 1, "watching starts the count comparison")
config.REQUEST_ARRIVAL_TRIGGER_SECONDS = 0
notices.watch()
check.equal(triggers(), 1, "a setting of 0 starts none")

harness.cleanup()
raise SystemExit(check.report())
