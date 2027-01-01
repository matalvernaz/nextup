"""Runtime configuration, all from environment so nothing secret lands in the image.

Every backend is optional and independently so. A deployment with only Radarr
configured serves films and says nothing about series or music -- that is the
ordinary case, not a degraded one, and it is why this service does not depend
on any particular acquisition tool being present.
"""
import os

from . import seasons


def _text(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _int(name: str, default: int) -> int:
    """A whole number, not below zero, from the environment.

    A value that is present but will not parse raises. Reading
    `RADARR_QUALITY_PROFILE_ID=six` as the default of 0 instead disqualifies
    the backend outright -- `Arr.configured` requires a profile above zero --
    so films stop being offered at all, on a container that starts, reports
    healthy and logs only that a backend is not configured. A container that
    refuses to start and names the variable is far easier to find.

    A negative number is refused for the same reason rather than a different
    one. Nothing here has a meaning below zero, and each one fails in its own
    quiet way: a negative cap reads as an allowance of nothing and refuses every
    request, a negative interval kills the upkeep thread on its first sleep, and
    a negative window hides every row it was meant to show. None of those says
    anything about the setting that caused it.
    """
    raw = _text(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise RuntimeError(
            f"{name} must be a whole number, not {raw!r}") from None
    if value < 0:
        raise RuntimeError(f"{name} cannot be negative, and is {value}")
    return value


def _ids(name: str) -> list[str]:
    """A comma-separated list of Jellyfin ids, dashes and case normalised away."""
    return [x.strip().replace("-", "").lower()
            for x in _text(name).split(",") if x.strip()]


SERVICE_NAME = "nextup"

API_VERSION = 1

# Where clients reach this service at the Jellyfin origin, e.g.
# "https://jellyfin.example.com/nextup". Optional, and used only to check those
# routes are really there -- see app/selfcheck.py. Unset means the check does
# not run, which is right for an install serving only the browser pages.
#
# Comma-separated, because a deployment that also answers the audiobook
# service's old prefix has a second same-origin route, and it fails the same
# silent way as the first: a client reads Jellyfin's own 404 as "not
# installed" and says nothing.
PUBLIC_URLS = [x.strip().rstrip("/")
               for x in _text("PUBLIC_URL").split(",") if x.strip()]

# Jellyfin is the single library of record. Nextup never treats an acquisition
# tool as a catalogue of what is owned: those tools know only what they
# themselves fetched, which on an established server is a small fraction of it.


def _flag(name: str, default: bool = False) -> bool:
    """A yes/no from the environment. Anything unrecognised is the default."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


# The trusted forward-auth proxy supplies this for browser requests. The JSON
# API never reads it -- see `api.caller`.
AUTH_USER_HEADER = _text("AUTH_USER_HEADER", "X-Auth-Request-Preferred-Username")

# Whether a request naming a user in that header is believed.
#
# **Off unless the deployment says otherwise**, because a header is not a
# credential: it is trusted ahead of the signed session cookie, so anyone who
# can reach this application directly can claim to be anybody, including an
# administrator. Behind a forward-auth proxy that is exactly right -- the proxy
# is the authority and strips what the client sent. Reachable on its own port,
# as the compose this repository ships makes it, it is a sign-in bypass.
#
# There is no safe default that is also convenient, so this picks safe. An
# installation with a proxy sets it once, and until it does the pages fall
# through to their own sign-in form rather than to whatever was in a header.
TRUST_PROXY_AUTH_HEADER = _flag("TRUST_PROXY_AUTH_HEADER")

# Deliberately empty, and deliberately not a name. This is the identity assumed
# for a browser request arriving with no proxy header. A default that names
# somebody means a fresh install elsewhere quietly resolves a person who does
# not exist there, so unset the pages refuse rather than guess.
JELLYFIN_USER = _text("JELLYFIN_USER")

# Which Jellyfin libraries each medium covers. Unset means "every view whose
# collection type matches", which is right on almost every server and saves an
# install from copying ids out of a URL.



# No default. Radarr ships seven profiles and which one a household wants is a
# real choice about disk and bandwidth; picking one here would make that choice
# silently and wrongly. An unset profile disables films, and the log says so.

# Discovered when there is exactly one, which is the usual arrangement. Unlike
# the quality profile this is not a judgement call -- there is nothing to choose
# between -- so discovery is safe and one less thing to configure.



# What to monitor when a series is added. Sonarr's own vocabulary, passed
# through: `all`, `firstSeason`, `future`, `missing`, `existing`, `none`.
# `all` is the default because somebody asking for a series they do not have
# means the series, and a first-season default silently half-fills the request.
SONARR_MONITOR = _text("SONARR_MONITOR", "all")
SONARR_SEASON_FOLDER = _text("SONARR_SEASON_FOLDER", "true").lower() != "false"

# Which seasons of a series somebody gets when they have not chosen for
# themselves: `all`, `latest`, `new` or `range:1-2`. Empty means nobody is
# given one, so a client asks each person to choose before their first series;
# a request that still arrives without a choice (an older client) monitors
# `SONARR_MONITOR`, as before. Refused at start-up when it does not parse:
# misread, it would quietly decide how much of every show is downloaded.
SERIES_SEASONS_DEFAULT = _text("SERIES_SEASONS_DEFAULT", "")
if SERIES_SEASONS_DEFAULT and seasons.decode(SERIES_SEASONS_DEFAULT) is None:
    raise ValueError(
        f"SERIES_SEASONS_DEFAULT={SERIES_SEASONS_DEFAULT!r} is not a choice of "
        "seasons; use all, latest, new, or range:<first>-<last>")

# How long asking for the latest season waits for Sonarr to list the episodes,
# which is the only way to tell an aired season from one that is merely
# announced. Usually a few seconds; Sonarr can queue it behind other work.
SONARR_LATEST_WAIT_SECONDS = _int("SONARR_LATEST_WAIT_SECONDS", 45)


# Buskarr's JSON API refuses every request unless this matches the key it was
# started with. Unset here disables music, exactly as an unset Radarr key
# disables films.


# --- Books ------------------------------------------------------------------
#
# Listenarr acquires; Audible supplies the similarity graph and the blurbs;
# Jellyfin remains the library of record. As with every other backend, an
# unset URL means this deployment simply does not offer books.

# No default. The audiobook service this came from defaulted to
# "http://listenarr:4545", which was right when it was the only thing running
# and wrong the moment the code shipped to somebody else: a default URL makes
# `configured` true by shape, so books were offered on installs where nothing
# was listening.


# Which Jellyfin libraries hold audiobooks. Unset means every view whose
# collection type matches, the same rule the other three media follow.


# Marketplaces to consult, in order. A LIST, not one value, because a library
# can genuinely span two: measured 2026-08-28, B0CWW1L8NL exists on audible.ca
# and not on .com while B0HC7V8ZR4 exists on .com and not on .ca. Whichever
# single region were chosen, the other store's books would answer with an
# empty product -- and an empty product is what let a request be filled with
# the wrong book. First is preferred: it decides ties and it is the region an
# item is filed under when both stores have it.
AUDIBLE_REGIONS = [r.strip().lower()
                   for r in _text("AUDIBLE_REGIONS", "ca,us").split(",")
                   if r.strip()] or ["ca"]

#: The preferred marketplace, for callers that can only carry a single value.
AUDIBLE_REGION = AUDIBLE_REGIONS[0]

# The one persistent Jellyfin playlist the book shelf is written into, updated
# in place. Recreating it would churn item ids and reset the client's view
# every run. A playlist and not a collection: collections are server-global
# and a shelf belongs to one account.
PLAYLIST_NAME = _text("PLAYLIST_NAME", "Next Read")

# Whose shelf gets that bare name. Everybody else's is suffixed with their
# account name, because a playlist belongs to one account and ten accounts
# writing one playlist is ten accounts overwriting each other.
#
# The same coupling IGNORED_RATING_USER was cut out of, and it bites the same
# way: gated on JELLYFIN_USER, a household that leaves that empty on purpose
# has no configured account at all, so the existing playlist every client is
# already subscribed to stops being the one written and goes stale in place
# while a second one fills up beside it.
#
# Defaults to JELLYFIN_USER so a deployment that had the old coupling keeps
# the old behaviour.
PLAYLIST_OWNER = _text("PLAYLIST_OWNER") or JELLYFIN_USER

# How often the book shelves -- and so the playlist they are written into --
# are refreshed for accounts that have one. Zero turns the pass off, leaving
# the playlist written only when something asks for a shelf.
#
# Six hours rather than the shelf cache's one, because this is upkeep for
# readers who are not waiting: a person opening the page or the app gets a
# rebuild on their own timing regardless.
BOOK_UPKEEP_HOURS = _int("BOOK_UPKEEP_HOURS", 6)

# How long a cached Audible similar-products response stays fresh. That
# endpoint is unauthenticated and must never be hit on a page load.
SIMS_TTL_HOURS = _int("SIMS_TTL_HOURS", 168)

# A blurb and a runtime, which change about as often as a book is re-issued.
PRODUCT_TTL_HOURS = _int("PRODUCT_TTL_HOURS", 720)

# Audible caps sims responses; ask for a useful spread per seed.
SIMS_PER_SEED = _int("SIMS_PER_SEED", 10)

# How long a cached TMDb recommendation list stays fresh. A week, like Audible
# sims: the graph moves as people watch things, but not within a shelf build.
TMDB_TTL_HOURS = _int("TMDB_TTL_HOURS", 168)

# A book's community rating. Long, because it is an average over thousands of
# readers and a month of new ones will not move it -- and because the lookup
# that produces it is the expensive part of the shelf.
BOOK_RATING_TTL_HOURS = _int("BOOK_RATING_TTL_HOURS", 720)

# How many books one shelf build may look up for the first time.
#
# Not a rate limit -- a budget. Ten household accounts times forty candidates
# times three catalogues is more lookups in one upkeep pass than Google Books
# allows an unauthenticated address in a day, and the pass runs every six
# hours. So each build spends this many on cold books and leaves the rest to
# the next pass. Shelves converge over a few passes; a build that differs from
# a fully warm one is the cache-age drift the audit already ruled is not a
# defect, not a wrong answer.
BOOK_RATING_LOOKUPS_PER_BUILD = _int("BOOK_RATING_LOOKUPS_PER_BUILD", 25)

# How many recommendations a book shelf shows.
MAX_SHELF = _int("MAX_SHELF", 40)

# How many books one "ask for the rest of this series" tap may request. A
# series can run to forty volumes, and one tap quietly turning into forty
# acquisitions is not what anybody meant by it. The rest are asked for on the
# next tap, which skips whatever is already on order. Non-keyholders are
# bounded by BOOK_DAILY_CAP as well, whichever is smaller.
SERIES_WANT_LIMIT = _int("SERIES_WANT_LIMIT", 10)

# Whether asking for a whole book series also follows it: a book that comes
# out in it later is asked for on the asker's behalf, charged like any ask of
# theirs, so past the day's allowance it waits like any other. See
# `books.follow`.
FOLLOW_SERIES = _flag("FOLLOW_SERIES", True)

# A book library of GraphicAudio's own releases. GraphicAudio sells its full-cast
# dramatizations itself, and a household that buys them there keeps them apart
# from its readings; their names there match nothing in the Audible catalogue
# ("Battle Mage Farmer 1: Domestication", "001 Pilgrimage To Hell"), and they
# carry no ASIN. Naming the library lets a book search say a dramatization is
# already held. Comma-separated Jellyfin library ids. Unset: no library is
# GraphicAudio's, and nothing changes. See app/books/versions.py.
GRAPHIC_AUDIO_LIBRARY_IDS = _ids("GRAPHIC_AUDIO_LIBRARY_IDS")

# Never ask for GraphicAudio's dramatizations through the audiobook service.
# For a household that gets them from GraphicAudio, whose copies are better than
# Audible's: a request for one is refused, Discover does not offer one, and a
# followed series does not ask for one. Off unless set.
REFUSE_GRAPHIC_AUDIO = _flag("REFUSE_GRAPHIC_AUDIO")
# How often each followed series is looked at again. A new book is news for
# days rather than minutes, and every look is a catalogue listing.
FOLLOW_CHECK_HOURS = _int("FOLLOW_CHECK_HOURS", 24)
# The most new books one look at one series will ask for. More at once is a
# catalogue that changed how it lists the series, not a series that published
# that many books overnight, and is left for a person to ask for.
FOLLOW_MOST_NEW = _int("FOLLOW_MOST_NEW", 3)

# Signed rating mode -- where a low score pushes a neighbourhood away rather
# than merely failing to pull it -- begins here and reaches full strength over
# RATINGS_RAMP_SPAN more ratings. A hard gate was tried first and produced
# exactly the lurch it was written to prevent: at the threshold every unrated
# seed dropped from parity with a rated one in a single pass, so half the
# shelf reordered the moment one rating landed.
MIN_RATINGS_FOR_SIGNED_MODE = _int("MIN_RATINGS_FOR_SIGNED_MODE", 5)
RATINGS_RAMP_SPAN = _int("RATINGS_RAMP_SPAN", 15)

# Jellyfin item ids whose rating is known to be wrong and cannot be corrected
# -- Jellyfin has no route that clears one, only one that overwrites it.
#
# Empty by default. It carried one hardcoded id for a long time, which was
# correct for the library it was written against and meaningless anywhere
# else: a fresh install elsewhere would have silently discounted whichever of
# its own books happened to share that id.
IGNORED_RATING_ITEM_IDS = frozenset(_ids("IGNORED_RATING_ITEM_IDS"))

# Whose ratings the list above applies to, by Jellyfin account name.
#
# It used to be whoever JELLYFIN_USER named, which coupled two settings that
# have nothing to do with each other: JELLYFIN_USER is the identity a browser
# request falls back to when no proxy header is present, and a household
# service leaves it empty on purpose so a missing header cannot hand one
# person's allowance to anybody. Setting it empty for that reason silently
# turned the ignore list off -- caught by comparing two deployments that
# differed only in that variable, and invisible in either one alone.
#
# Defaults to JELLYFIN_USER so a deployment that had the old coupling keeps
# the old behaviour.
IGNORED_RATING_USER = _text("IGNORED_RATING_USER") or JELLYFIN_USER

# Keyword search is the only channel that can surface a book with no
# connection whatever to a finished one -- and it is OFF, because measured on
# real data it does not work yet. Audible's genre tags are far too broad
# ("Children's Audiobooks", inherited from full-cast editions, returned The
# Gruffalo), and at a small seed count the TF-IDF profile's own top terms are
# proper nouns and blurb boilerplate rather than a genre signature. What would
# fix it is more ratings, not more code.
KEYWORD_PULL_ENABLED = _text("KEYWORD_PULL_ENABLED", "false").lower() == "true"
KEYWORD_QUERIES_MAX = _int("KEYWORD_QUERIES_MAX", 4)
KEYWORD_SHELF_SHARE = float(_text("KEYWORD_SHELF_SHARE", "0.25"))

# A dismissal means "not now", not an irreversible judgement. Taste changes,
# editions change, and an accidental tap must not suppress a book forever.
DISMISS_TTL_DAYS = _int("DISMISS_TTL_DAYS", 30)

# Recommendation snapshots make requests and dismissals attributable to the
# ranker run that produced them. Kept long enough to compare outcomes across a
# few release cycles without turning a small SQLite file into an unbounded
# ledger.
ATTRIBUTION_RETENTION_DAYS = _int("ATTRIBUTION_RETENTION_DAYS", 180)

BOOK_DAILY_CAP = _int("BOOK_DAILY_CAP", 3)

# How long a book reads as "on its way" before it reads "still looking".
#
# Its own setting rather than the shared one, because the four media are
# acquired on different rhythms and this number means "long enough that a
# normal acquisition never trips it". Listenarr sweeps every six hours, so two
# cycles is twelve; a film or an episode is a different question and keeps
# STILL_LOOKING_AFTER_HOURS.
#
# Not a failure state either way: the request stays monitored and the
# acquisition tool's own sweep keeps retrying.
BOOK_STILL_LOOKING_AFTER_HOURS = _int(
    "BOOK_STILL_LOOKING_AFTER_HOURS", 12)

DB_PATH = _text("DB_PATH", "/data/nextup.db")

# How many catalogue hits to return. What a person can stand to hear read out
# in one list, not what the backend can produce.
SEARCH_LIMIT = _int("SEARCH_LIMIT", 25)

# Requests per account per day, per medium, for accounts that are not Jellyfin
# administrators. Separate counters because the media are not the same size:
# a film is one file, a series is a season or ten, and one artist resolved to
# 922 tracks on the library this was built against. One shared number would let
# a single series add spend what looks like one request and cost fifty.
MOVIE_DAILY_CAP = _int("MOVIE_DAILY_CAP", 3)
SERIES_DAILY_CAP = _int("SERIES_DAILY_CAP", 1)
MUSIC_DAILY_CAP = _int("MUSIC_DAILY_CAP", 3)

# --- Podcasts ---------------------------------------------------------------
#
# Recommended, never asked for: podcasts are added through the Jellyfin fork
# (Matt, 2026-10-27). Apple's podcast catalogue, which needs no key, answers
# the suggestions of shows the library does not hold.
# PODCAST_DAILY_CAP and PODCAST_EPISODES_DEFAULT went with asking; a value
# still set for either is ignored.

# Which of Apple's storefronts answers searches. Podcasts are the same in all
# of them but availability is per store; `us` is the largest.
ITUNES_COUNTRY = _text("ITUNES_COUNTRY", "us").lower()
# The storefronts an Apple Music export's song ids are looked up in, in order.
# An id is the same in every store, but a store only answers for what it
# sells, so an id the first one misses is asked of the next.
ITUNES_LOOKUP_COUNTRIES = tuple(
    c.strip().lower() for c in _text("ITUNES_LOOKUP_COUNTRIES", "us,ca,gb").split(",")
    if c.strip())

PODCAST_RECOMMENDATION_LIMIT = _int("PODCAST_RECOMMENDATION_LIMIT", 20)
PODCAST_RECOMMENDATION_CACHE_SECONDS = _int(
    "PODCAST_RECOMMENDATION_CACHE_SECONDS", 3600)
# How long a shelf of catalogue suggestions is kept per account. It costs a
# few catalogue searches to build and the catalogue moves slowly.
PODCAST_SUGGESTIONS_TTL_HOURS = _int("PODCAST_SUGGESTIONS_TTL_HOURS", 6)

# What each kind of music request spends out of MUSIC_DAILY_CAP. An artist is
# a whole discography, so at the default cap it is the day's music allowance in
# one request -- which is the honest price rather than a refusal.
MUSIC_ARTIST_COST = _int("MUSIC_ARTIST_COST", 3)
MUSIC_ALBUM_COST = _int("MUSIC_ALBUM_COST", 1)
MUSIC_TRACK_COST = _int("MUSIC_TRACK_COST", 1)

# The most rows one uploaded list may hold. Not a technical limit: every row
# is a catalogue search, so a file ten times this size is an hour of somebody
# else's rate limit spent before a person sees anything to tick. Splitting a
# long list is a minute's work and is asked for rather than guessed at.
IMPORT_MAX_ROWS = _int("IMPORT_MAX_ROWS", 500)

# The same for a list of music, which is where the long lists are: a whole
# library exported from a streaming service runs to thousands of songs. The
# import queue below is what makes one that size worth taking.
IMPORT_MAX_ROWS_MUSIC = _int("IMPORT_MAX_ROWS_MUSIC", 5000)

# And the most bytes, read before the file is parsed. Five thousand rows of a
# streaming service's export, the longest list this takes, is two or three
# megabytes. EchoFin refuses a file over 5 MiB before sending it, and this
# matches it so the two never disagree about the same file.
IMPORT_MAX_BYTES = _int("IMPORT_MAX_BYTES", 5 * 1024 * 1024)

# Songs a day that one account's imported music may hand to buskarr, apart from
# MUSIC_DAILY_CAP for asking one at a time. Past it, the rest of a list waits
# in the import queue and goes in on later days by itself. buskarr takes turns
# between people, so this sets how fast one list arrives, not whether anybody
# else has to wait for it. Administrators are not limited.
IMPORT_MUSIC_DAILY_SONGS = _int("IMPORT_MUSIC_DAILY_SONGS", 200)

# What an album and a whole artist are held at against that, in songs, until
# buskarr reports how many it actually added (`wants.settle_import_charges`).
# An album whose catalogue entry lists its tracks is held at that number
# instead. Measured in buskarr on 2026-10-05: album adds came to 15 and 16
# songs, artist adds to a median of 99 (mean 194, the largest 922).
IMPORT_ALBUM_SONGS = _int("IMPORT_ALBUM_SONGS", 12)
IMPORT_ARTIST_SONGS = _int("IMPORT_ARTIST_SONGS", 100)

# How often the import queue is checked for songs that can go in now.
IMPORT_QUEUE_SECONDS = _int("IMPORT_QUEUE_SECONDS", 600)

# How long a song of an imported playlist that was not in the library yet is
# waited for before it is given up on. Long enough for the import queue to
# get through a big list at the daily allowance.
PLAYLIST_PENDING_DAYS = _int("PLAYLIST_PENDING_DAYS", 60)

# Between one row's catalogue search and the next. These land on third-party
# catalogues -- Deezer, MusicBrainz, iTunes, Audible -- and the way to find
# out where their rate limits are is to send five hundred queries at machine
# speed. Set it to 0 to import as fast as the network allows.
IMPORT_PAUSE_SECONDS = float(_text("IMPORT_PAUSE_SECONDS", "0.4"))

# How long a running import may go without finishing a row before it is
# assumed dead. A container restarted mid-pass leaves a batch nothing will
# ever move again, and a page that says "still working" forever is worse than
# one that says it stopped.
IMPORT_STALE_SECONDS = _int("IMPORT_STALE_SECONDS", 900)

# How long an imported list is kept afterwards. The report of what was asked
# for is the most useful page in the feature, so it outlives the visit that
# produced it -- but it is a copy of somebody's file and there is no reason to
# hold one for a week.
IMPORT_RETENTION_HOURS = _int("IMPORT_RETENTION_HOURS", 48)

# How long a request stays on the list after its media arrived. An arrival is
# the news, and a row that vanishes the moment it lands can only be noticed by
# its absence.
ARRIVED_VISIBLE_HOURS = _int("ARRIVED_VISIBLE_HOURS", 48)

# Past this, "on its way" would be a lie. Not a failure state: the request
# stays monitored and the acquisition tool's own sweep keeps retrying.
STILL_LOOKING_AFTER_HOURS = _int("STILL_LOOKING_AFTER_HOURS", 24)

# Whether an ask past somebody's daily allowance waits for a keyholder to
# approve, instead of being refused. Off unless a deployment says otherwise,
# so an install that has only ever had a hard limit keeps one.
#
# Only for a caller that can show somebody a waiting request: the browser
# pages always, a client when it says so on the ask. Imported lists never;
# they have their own allowance and queue. A keyholder's approval asks for the
# thing at no cost, and a decline is shown to the asker for
# ARRIVED_VISIBLE_HOURS.
APPROVALS = _flag("APPROVALS")

# Whether this server's Jellyfin can put a notice on somebody's phone, so
# people may ask to be told what happens to their requests (`notices`). Off
# unless a deployment says so: only Matt's fork of Jellyfin delivers them, and
# a stock server would be asked for something it does not have.
REQUEST_NOTICES = _flag("REQUEST_NOTICES")
# How often the requests of everybody who turned notices on are looked at, so
# an arrival is told without them having to open their list first.
REQUEST_NOTICE_ARRIVAL_SECONDS = _int("REQUEST_NOTICE_ARRIVAL_SECONDS", 900)
# How often Jellyfin's item counts are compared, so an arrival is looked for as
# soon as something new is in a library rather than at the next pass above,
# which stays as the fallback. Two small reads each time. 0 turns it off.
REQUEST_ARRIVAL_TRIGGER_SECONDS = _int("REQUEST_ARRIVAL_TRIGGER_SECONDS", 60)
# How long a download may make no progress before its request says it is stuck
# and its asker is told. Long enough that a slow swarm, or a seeder who comes
# back after a few hours, is not called stuck; short enough to be news the same
# day, while there is still time to do something about it. 0 never calls a
# download stuck.
REQUEST_STALLED_HOURS = _int("REQUEST_STALLED_HOURS", 6)

# How often waiting films and series nothing usable has been found for are
# looked at, to search again for any whose turn has come (`research`): a day
# after they were asked for, then two days after that, four, and every week
# from then. 0 never searches again, and leaves it to the tools' own feeds.
RESEARCH_PASS_SECONDS = _int("RESEARCH_PASS_SECONDS", 3600)
# The most searched for again in one pass, the longest waiting first. The rest
# wait for the next pass, so a backlog reaches the indexers a few at a time.
RESEARCH_PER_PASS = _int("RESEARCH_PER_PASS", 5)

# How often Radarr's and Sonarr's queues are looked at for a finished download
# they refused to add to the library only because its release was named
# slightly differently from the title, a leading "The" being the usual one, so
# that the tool can be asked to import it after all without anybody having to
# (`blocked_imports`). One small read of each queue a pass. 0 leaves every
# refused download for a person, as the tools do by themselves.
BLOCKED_IMPORT_PASS_SECONDS = _int("BLOCKED_IMPORT_PASS_SECONDS", 300)

# How often asks waiting for a keyholder are checked against their asker's
# allowance. One that fits goes through by itself, charged like any ask, so a
# keyholder who never gets to it costs the asker a day at most.
HELD_RELEASE_SECONDS = _int("HELD_RELEASE_SECONDS", 600)

# Where to say that something is waiting for a keyholder. Optional. Posted in
# ntfy's form -- the message as the body, `Title` and `Click` headers -- which
# an ntfy topic URL or anything that speaks the same takes as it is. A failure
# to deliver is logged and costs the ask nothing.
APPROVAL_NOTIFY_URL = _text("APPROVAL_NOTIFY_URL")
# Sent as a bearer token with that post, where the receiver needs one.
APPROVAL_NOTIFY_TOKEN = _text("APPROVAL_NOTIFY_TOKEN")
# How long the post may take. It runs beside the ask, never in front of it.
APPROVAL_NOTIFY_TIMEOUT_SECONDS = _int("APPROVAL_NOTIFY_TIMEOUT_SECONDS", 10)

# Where the browser pages are reached, e.g. "https://nextup.example.com".
# Optional; it is what a notice links to. Not PUBLIC_URL, which is where
# clients reach the API at the Jellyfin origin and has no pages behind it.
PAGES_URL = _text("PAGES_URL").rstrip("/")

# How long an introspected access token is trusted without re-asking Jellyfin.
# Short on purpose: expiry is the only thing that makes a token revoked in
# Jellyfin stop working here.
TOKEN_CACHE_SECONDS = _int("TOKEN_CACHE_SECONDS", 60)

# How long the library index -- what is already owned, by provider id -- is
# reused. Arrival is only ever as fresh as this.
OWNED_INDEX_TTL_SECONDS = _int("OWNED_INDEX_TTL_SECONDS", 900)

# Owned recommendation surfaces read Jellyfin only, so they add no catalogue
# account or API key to an installation. Results are cached per user, medium,
# and library: building one means asking Jellyfin for every eligible item with
# that user's play state attached.
MOVIE_RECOMMENDATION_LIMIT = _int("MOVIE_RECOMMENDATION_LIMIT", 20)
MOVIE_RECOMMENDATION_CACHE_SECONDS = _int(
    "MOVIE_RECOMMENDATION_CACHE_SECONDS", 3600)
SERIES_RECOMMENDATION_LIMIT = _int("SERIES_RECOMMENDATION_LIMIT", 20)
SERIES_RECOMMENDATION_CACHE_SECONDS = _int(
    "SERIES_RECOMMENDATION_CACHE_SECONDS", 3600)

LOG_LEVEL = _text("LOG_LEVEL", "INFO").upper()


# --- The settings a page can change ------------------------------------------
#
# These are looked up when they are read rather than fixed when this module is
# imported, because the Backends page can write them and a value that only
# took effect after a restart would be a page that appears to do nothing.
#
# Precedence is environment, then what was saved from a page, then the default.
# The environment winning is deliberate: a value in a compose file is a
# statement about a deployment, and a page that silently overrode it would make
# that file a lie. The page says which settings are held that way instead of
# offering to change them.
#
# Reached through `__getattr__`, which Python calls only when an attribute is
# not found the ordinary way -- which is why none of these is assigned above.
# Nothing in this codebase does `from .config import RADARR_URL`, so every read
# goes through here.

#: name -> (kind, default). `text`, `int`, or `ids`.
_SETTABLE = {
    # What the setup form is prefilled with, and what a deployment that says
    # nothing gets. `host.docker.internal` because the shipped compose file
    # publishes a port and maps that name to the host, so it is right for a
    # Jellyfin running on the same machine -- the ordinary first install.
    # Somebody whose Jellyfin shares a Docker network changes it to the
    # container name, which the form says.
    "JELLYFIN_URL": ("text", "http://host.docker.internal:8096"),
    # No default and no longer required at import. It used to be
    # `os.environ["JELLYFIN_TOKEN"]`, so a container with nothing configured
    # could not start at all -- which is exactly the container somebody has
    # the first time they run this, and it left them with a crash instead of a
    # setup page.
    "JELLYFIN_TOKEN": ("text", ""),

    "RADARR_URL": ("text", ""),
    "RADARR_API_KEY": ("text", ""),
    # No default. Radarr ships seven profiles and which one a household wants
    # is a real choice about disk and bandwidth, so it is asked rather than
    # guessed -- but it is asked with a list of that Radarr's own profiles to
    # choose from, not as a number to be found in another application's URL.
    "RADARR_QUALITY_PROFILE_ID": ("int", 0),
    "RADARR_ROOT_FOLDER": ("text", ""),

    "SONARR_URL": ("text", ""),
    "SONARR_API_KEY": ("text", ""),
    "SONARR_QUALITY_PROFILE_ID": ("int", 0),
    "SONARR_ROOT_FOLDER": ("text", ""),

    "BUSKARR_URL": ("text", ""),
    "BUSKARR_API_KEY": ("text", ""),


    # Recommendation sources outside the library, all optional and all dormant
    # without their credential. Each is off by default because each needs an
    # account somebody has to create, and a shelf built without any of them is
    # the shelf this service has always built.
    #
    # TMDb: the "people who liked this also liked" graph for films and shows.
    # Free key, registration only. Not their ratings -- Jellyfin's TMDb plugin
    # already writes `vote_average` onto every item as `CommunityRating`.
    "TMDB_API_KEY": ("text", ""),
    # Google Books: a book's average rating. A key rather than the keyless
    # form, which shares one quota across every unauthenticated caller and was
    # measured exhausted from this address -- 429, "Quota exceeded ... for
    # consumer project_number:624717413613" -- before a single request of ours.
    "GOOGLE_BOOKS_API_KEY": ("text", ""),
    # Hardcover: a book's average rating, from the catalogue with the most of
    # them now that Goodreads and StoryGraph publish no API at all. Personal
    # access token from an account.
    "HARDCOVER_TOKEN": ("text", ""),

    "LISTENARR_URL": ("text", ""),
    "LISTENARR_QUALITY_PROFILE_ID": ("int", 1),

    # Audio description for what is already in the library. Sonarr and Radarr
    # hand describarr everything they download, so this is only ever about the
    # backlog. Unset means the control for it is not offered at all.
    "DESCRIBARR_URL": ("text", ""),
    # Optional by describarr's own design -- it treats an unset key as "the
    # docker network is the boundary", which is how it is deployed here.
    "DESCRIBARR_API_KEY": ("text", ""),

    # Unset means every Jellyfin view whose collection type matches, which is
    # right on almost every server and saves an install from copying ids out
    # of a browser URL.
    "MOVIE_LIBRARY_IDS": ("ids", ()),
    "SERIES_LIBRARY_IDS": ("ids", ()),
    "MUSIC_LIBRARY_IDS": ("ids", ()),
    "BOOK_LIBRARY_IDS": ("ids", ()),
    "PODCAST_LIBRARY_IDS": ("ids", ()),
}


def _coerce(name: str, kind: str, raw: str, default, from_env: bool):
    if kind == "ids":
        return [x.strip().replace("-", "").lower()
                for x in raw.split(",") if x.strip()]
    if kind == "int":
        try:
            return int(raw)
        except ValueError:
            if from_env:
                # The same refusal as before: a container that will not start
                # and names the variable is far easier to find than one that
                # starts, reports healthy, and quietly stops offering films
                # because `six` read as zero.
                raise RuntimeError(
                    f"{name} must be a whole number, not {raw!r}") from None
            # Saved from a page, where it was validated at the time. If it is
            # broken now, something else broke it, and raising here would make
            # every page a 500 with no way to reach the one that fixes it.
            log_broken_setting(name, raw)
            return default
    return raw


def log_broken_setting(name: str, raw: str) -> None:
    from . import logs
    logs.get("config").error(
        "stored %s is %r, which is not a whole number; using the default",
        name, raw)


def __getattr__(name: str):
    spec = _SETTABLE.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    kind, default = spec
    raw = os.environ.get(name, "").strip()
    if raw:
        return _coerce(name, kind, raw, default, from_env=True)
    from . import settings
    stored = settings.get(name)
    if stored:
        return _coerce(name, kind, stored, default, from_env=False)
    return list(default) if kind == "ids" else default


def settable_names() -> tuple[str, ...]:
    """Every setting a page may change, in a stable order."""
    return tuple(_SETTABLE)
