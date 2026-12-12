"""The request ledger, imported lists and audiobook caches in one SQLite file.

Delete this database and you lose the record of who asked for what, plus a
similarity graph and a taste model that cost requests to build: the films and
series themselves stay in Radarr and Sonarr, the books stay in Listenarr, and
the library stays in Jellyfin. Import reports and their original uploads are
also kept here, so back this file up before maintenance.

The ledger is keyed `(user_key, medium, item_key)` rather than on an
identifier alone. Two media can hand out the same number -- TMDB 1399 is a
series and TMDB 1399 is also a film -- and a key that leaves the medium out
would let one of them satisfy a request for the other. A book row is
`(user_key, 'book', asin)`, which is what made merging the audiobook service's
own ledger a copy rather than a reshape.
"""
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from . import config, logs

log = logs.get("store")

# Bumped whenever the shape of a cached sims payload changes. A stale entry is
# worse than a miss: it looks fresh and silently scores zero on fields that
# were not being kept when it was written.
SIMS_SCHEMA_VERSION = 4

# The same idea for cached Audible products, versioned apart from sims so a
# reshaped product does not throw away a similarity graph that costs one
# request per seed per axis to rebuild.
PRODUCTS_SCHEMA_VERSION = 3

# And again for anything cached from an outside catalogue that is not Audible:
# TMDb's recommendation graph, and a book's community rating. Versioned apart
# for the same reason the two above are -- reshaping one of these must not cost
# a similarity graph that is one request per seed to rebuild.
EXTERNAL_SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    user_key     TEXT NOT NULL,
    medium       TEXT NOT NULL,
    item_key     TEXT NOT NULL,
    unit         TEXT NOT NULL,
    title        TEXT NOT NULL DEFAULT '',
    year         TEXT NOT NULL DEFAULT '',
    cost         INTEGER NOT NULL DEFAULT 1,
    backend_id   TEXT NOT NULL DEFAULT '',
    -- Books only, and load-bearing there. An audiobook does not arrive under
    -- the ASIN it was asked for: the marketplace it was found in and the
    -- tagger's marketplace issue different ASINs for the same edition, so
    -- arrival is decided on the title with an author to agree with it.
    authors      TEXT NOT NULL DEFAULT '',
    -- Series only: which seasons were asked for. See `seasons.decode`.
    seasons      TEXT NOT NULL DEFAULT '',
    -- The catalogue's picture and blurb for what was asked for, so the list
    -- of requests can show and summarise it. Empty where there was none.
    image_url    TEXT NOT NULL DEFAULT '',
    overview     TEXT NOT NULL DEFAULT '',
    requested_at REAL NOT NULL,
    fulfilled_at REAL,
    PRIMARY KEY (user_key, medium, item_key)
);
CREATE INDEX IF NOT EXISTS requests_by_day
    ON requests(user_key, medium, requested_at);
CREATE INDEX IF NOT EXISTS requests_by_item
    ON requests(medium, item_key);

-- When an account was last given its day's requests back, per medium.
--
-- A marker rather than a rewrite of the ledger. The alternative -- backdating
-- `requested_at` until the rows fall out of the day's window -- spends the one
-- record of when a thing was actually asked for, which is also what decides
-- when "on its way" becomes "still looking" and how the list is ordered.
CREATE TABLE IF NOT EXISTS allowance_resets (
    user_key TEXT NOT NULL,
    medium   TEXT NOT NULL,
    reset_at REAL NOT NULL,
    PRIMARY KEY (user_key, medium)
);

-- What one account is allowed in a day on one medium, where that differs from
-- what the setting says.
--
-- An override rather than a copy: no row means the configured cap, so raising
-- MOVIE_DAILY_CAP still raises it for everybody who has not been given a
-- number of their own. Storing every account's cap here instead would freeze
-- the household at whatever the setting happened to be the day each account
-- was first seen.
--
-- Zero is a real value and means an allowance of nothing. Absent is the only
-- way to say "the default", which is why clearing deletes the row rather than
-- writing a NULL.
CREATE TABLE IF NOT EXISTS account_caps (
    user_key  TEXT NOT NULL,
    medium    TEXT NOT NULL,
    daily_cap INTEGER NOT NULL,
    set_at    REAL NOT NULL,
    PRIMARY KEY (user_key, medium)
);

-- An ask past somebody's daily allowance, waiting for a keyholder to say yes
-- or no.
--
-- Its own table and not a state on `requests`, because a row there means the
-- acquisition tool has the thing: arrival, cancel, the household waiting
-- counts and the deletion guard all read it that way. Nothing here has been
-- handed to anything. Approving one asks for it the ordinary way, which is
-- what writes the `requests` row, and the row here goes.
--
-- `hit` is what the ask carried, as JSON, so approving it later hands the
-- acquisition tool exactly what it would have had at the time. `choice` is
-- a series' seasons, in its short form. (A podcast's episodes, on a row from
-- before podcasts were added through Jellyfin.)
-- `state` is 'waiting' or 'declined'; a declined row stays for the asker to
-- read for a while and then goes.
CREATE TABLE IF NOT EXISTS held_requests (
    user_key   TEXT NOT NULL,
    medium     TEXT NOT NULL,
    item_key   TEXT NOT NULL,
    unit       TEXT NOT NULL,
    title      TEXT NOT NULL DEFAULT '',
    year       TEXT NOT NULL DEFAULT '',
    image_url  TEXT NOT NULL DEFAULT '',
    overview   TEXT NOT NULL DEFAULT '',
    hit        TEXT NOT NULL DEFAULT '{}',
    choice     TEXT NOT NULL DEFAULT '',
    state      TEXT NOT NULL,
    reason     TEXT NOT NULL DEFAULT '',
    asked_at   REAL NOT NULL,
    decided_at REAL,
    decided_by TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (user_key, medium, item_key)
);
CREATE INDEX IF NOT EXISTS held_by_item
    ON held_requests(medium, item_key, state);

-- A book series somebody asked for whole. New books in it are asked for on
-- their behalf as they come out (`books.follow`). `known` is every book of the
-- series already published when it was last looked at, as JSON, written the
-- way `series._identity` writes a book (its position, else its title), so a
-- book outside it is a new one. `series` is the name the ask was made under,
-- which is also the key a held series ask and its approval use.
--
-- In SCHEMA rather than BOOK_SCHEMA: a version bump drops everything in that
-- one, and this is something a person asked for.
CREATE TABLE IF NOT EXISTS followed_series (
    user_key       TEXT NOT NULL,
    series         TEXT NOT NULL,
    anchor_item_id TEXT NOT NULL DEFAULT '',
    title          TEXT NOT NULL DEFAULT '',
    known          TEXT NOT NULL DEFAULT '[]',
    followed_at    REAL NOT NULL,
    checked_at     REAL NOT NULL,
    PRIMARY KEY (user_key, series)
);

-- A film or an episode somebody asked to have described, so they can be told
-- when it is (`notices`). describarr keeps what became of the work; this keeps
-- who asked, which it does not know. `item_id` is the Jellyfin item they asked
-- about, and `title` what the notice calls it. Asking again for the same title
-- moves `asked_at` on rather than adding a row.
--
-- In SCHEMA rather than BOOK_SCHEMA: a version bump drops everything in that
-- one, and this is something a person asked for.
CREATE TABLE IF NOT EXISTS description_asks (
    user_key TEXT NOT NULL,
    item_id  TEXT NOT NULL,
    title    TEXT NOT NULL DEFAULT '',
    asked_at REAL NOT NULL,
    PRIMARY KEY (user_key, item_id)
);

-- What one account has told this service about itself, as opposed to what the
-- household has told it about its wiring. Today that is one thing: a personal
-- Hardcover token, which names a person -- `me` answers with the account that
-- issued it -- and reads that person's own ratings and shelves.
--
-- In SCHEMA rather than BOOK_SCHEMA deliberately. Everything in that one is a
-- cache and is DROPPED on a version bump; this is something somebody typed in,
-- and losing it silently would look like a feature that stopped working.
CREATE TABLE IF NOT EXISTS user_settings (
    user_key TEXT NOT NULL,
    name     TEXT NOT NULL,
    value    TEXT NOT NULL,
    set_at   REAL NOT NULL,
    PRIMARY KEY (user_key, name)
);

-- A list somebody uploaded, part way between arriving and being asked for.
--
-- In SCHEMA rather than BOOK_SCHEMA even though every row of it is
-- disposable: a version bump DROPS everything in that one, and the thing this
-- holds is a file a person is in the middle of importing. Losing a cache
-- costs seconds; losing this loses a five-hundred-row match they waited for
-- and have not yet looked at.
--
-- `payload` is the whole batch as JSON -- the parsed rows, what each matched,
-- and afterwards what became of each request. One blob rather than a table of
-- rows because nothing ever queries inside it: it is written once by the
-- matching pass, read whole by the page, and deleted. `done` is out here on
-- its own because it is the one field that changes while somebody is watching,
-- and rewriting the blob per row to move a counter is five hundred writes of
-- everything to record one number.
CREATE TABLE IF NOT EXISTS imports (
    import_id  TEXT PRIMARY KEY,
    user_key   TEXT NOT NULL,
    medium     TEXT NOT NULL,
    state      TEXT NOT NULL,
    done       INTEGER NOT NULL DEFAULT 0,
    total      INTEGER NOT NULL DEFAULT 0,
    payload    TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    touched_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS imports_by_user
    ON imports(user_key, created_at);

-- Original uploads are kept apart from progress payloads, so polling a list
-- does not load or send the whole file. They expire with the import report.
CREATE TABLE IF NOT EXISTS import_sources (
    import_id TEXT PRIMARY KEY,
    data BLOB NOT NULL
);

-- One row of an imported list: what the file said, what the lookup found
-- (`state`) and what became of it (`outcome`, empty until something did).
-- Apart from the batch's JSON because rows arrive and are acted on one at a
-- time while somebody watches: appending to a blob of thousands of rows, or
-- editing one row inside it, rewrote all of it every time.
CREATE TABLE IF NOT EXISTS import_rows (
    import_id      TEXT NOT NULL,
    line           INTEGER NOT NULL,
    state          TEXT NOT NULL,
    data           TEXT NOT NULL,
    outcome        TEXT NOT NULL DEFAULT '',
    outcome_detail TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (import_id, line)
);

-- Playlists this service made for somebody from an imported list, by name.
-- Jellyfin will not say who owns a playlist when asked with this service's
-- key, so this is how a later list of the same name finds the playlist to add
-- to, and why a playlist of that name this service did not make is left alone.
CREATE TABLE IF NOT EXISTS import_playlists (
    user_key    TEXT NOT NULL,
    name_key    TEXT NOT NULL,
    name        TEXT NOT NULL,
    playlist_id TEXT NOT NULL,
    created_at  REAL NOT NULL,
    PRIMARY KEY (user_key, name_key)
);

-- Which line of which list each song this service put in a playlist came
-- from, so a song that turns up later can go in at its place in the list.
CREATE TABLE IF NOT EXISTS playlist_lines (
    playlist_id TEXT NOT NULL,
    import_id   TEXT NOT NULL,
    line        INTEGER NOT NULL,
    item_id     TEXT NOT NULL,
    PRIMARY KEY (playlist_id, import_id, line)
);

-- Songs of an imported playlist that were not in the library yet: asked for,
-- waiting, or already on their way. Each goes in when it turns up.
CREATE TABLE IF NOT EXISTS playlist_pending (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_key    TEXT NOT NULL,
    playlist_id TEXT NOT NULL,
    import_id   TEXT NOT NULL,
    line        INTEGER NOT NULL,
    title       TEXT NOT NULL,
    artist      TEXT NOT NULL,
    album       TEXT NOT NULL DEFAULT '',
    item_id     TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL
);

-- Rows of imported music lists that were ticked but did not fit in the day's
-- import allowance. Each is asked for by itself on a later day, oldest first,
-- and deleted once it has been. Kept apart from `imports` because a list is
-- finished, and its page says so, the moment it has been confirmed: these are
-- that person's to wait on, not the list's.
CREATE TABLE IF NOT EXISTS import_queue (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_key   TEXT NOT NULL,
    medium     TEXT NOT NULL,
    import_id  TEXT NOT NULL,
    line       INTEGER NOT NULL,
    label      TEXT NOT NULL,
    hit        TEXT NOT NULL,
    queued_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS import_queue_by_user
    ON import_queue(user_key, id);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- What one account has said about one suggestion: more like this, less like
-- this, already had it (app/taste.py). The person's own statement, kept until
-- they take it back, so it is ledger and not cache. A mark taken back keeps its
-- row with no opinion and had=0: `revision` is a counter across the whole
-- table, and a deleted row could make an account's newest revision go
-- backwards, which is what a shelf compares itself against to know it is stale.
CREATE TABLE IF NOT EXISTS taste_marks (
    user_key   TEXT NOT NULL,
    medium     TEXT NOT NULL,
    item_key   TEXT NOT NULL,
    surface    TEXT NOT NULL,
    opinion    TEXT NOT NULL DEFAULT '',
    had        INTEGER NOT NULL DEFAULT 0,
    title      TEXT NOT NULL DEFAULT '',
    details    TEXT NOT NULL DEFAULT '{}',
    marked_at  REAL NOT NULL,
    revision   INTEGER NOT NULL,
    PRIMARY KEY (user_key, medium, item_key)
);
CREATE INDEX IF NOT EXISTS taste_marks_by_revision
    ON taste_marks(user_key, medium, revision);

-- How far each download in flight had got when last looked at, and since when
-- it has stood there (app/phases.py). What tells a stuck download from a slow
-- one, which no acquisition tool's own status does reliably. Disposable: losing
-- it only starts each download's clock again.
CREATE TABLE IF NOT EXISTS download_progress (
    download_key TEXT PRIMARY KEY,
    amount       INTEGER NOT NULL,
    changed_at   REAL NOT NULL,
    seen_at      REAL NOT NULL
);

-- What each account has been told went wrong with a request it is waiting on:
-- which phase (app/notices.py). Kept so a restart does not say it again, and
-- kept per request rather than per download, so a title that fails, is grabbed
-- again and fails again is said once, not at every retry. Dropped once the
-- request stops waiting.
CREATE TABLE IF NOT EXISTS request_troubles (
    user_key TEXT NOT NULL,
    medium   TEXT NOT NULL,
    item_key TEXT NOT NULL,
    phase    TEXT NOT NULL,
    told_at  REAL NOT NULL,
    PRIMARY KEY (user_key, medium, item_key, phase)
);

-- How many times a waiting film or series nothing usable was found for has
-- been searched for again, and when last (app/research.py). Per thing, not per
-- account: everybody waiting on one film is one search. Dropped once nobody is
-- waiting on it.
CREATE TABLE IF NOT EXISTS research (
    medium      TEXT NOT NULL,
    item_key    TEXT NOT NULL,
    searches    INTEGER NOT NULL,
    searched_at REAL NOT NULL,
    PRIMARY KEY (medium, item_key)
);
"""

#: The audiobook engine's caches and its own user-scoped state. Separate from
#: the ledger above because none of it is a request: it is an Audible
#: similarity graph, a TF-IDF document model, and the shelves derived from
#: them. All of it is disposable -- a cold cache costs requests and seconds,
#: not correctness.
BOOK_SCHEMA = """
CREATE TABLE IF NOT EXISTS sims (
    cache_key   TEXT PRIMARY KEY,
    payload     TEXT NOT NULL,
    fetched_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audible_aliases (
    source_asin  TEXT PRIMARY KEY,
    audible_asin TEXT NOT NULL,
    resolved_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS external_facts (
    cache_key   TEXT PRIMARY KEY,
    payload     TEXT NOT NULL,
    fetched_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS shelves (
    user_key    TEXT PRIMARY KEY,
    payload     TEXT NOT NULL,
    computed_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS products (
    asin        TEXT PRIMARY KEY,
    payload     TEXT NOT NULL,
    fetched_at  REAL NOT NULL
);
-- What became of giving a requested book's library item the edition's own
-- details (books/stamp.py): one row per ASIN asked for, whoever asked.
CREATE TABLE IF NOT EXISTS book_stamps (
    asin        TEXT PRIMARY KEY,
    item_id     TEXT NOT NULL DEFAULT '',
    outcome     TEXT NOT NULL,
    attempts    INTEGER NOT NULL DEFAULT 1,
    stamped_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS doc_vectors (
    item_id     TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    payload     TEXT NOT NULL,
    built_at    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS submitted (
    asin         TEXT PRIMARY KEY,
    title        TEXT,
    user_key     TEXT NOT NULL,
    submitted_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS dismissed (
    user_key     TEXT NOT NULL,
    asin         TEXT NOT NULL,
    dismissed_at REAL NOT NULL,
    PRIMARY KEY (user_key, asin)
);
CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_key    TEXT NOT NULL,
    started_at  REAL NOT NULL,
    finished_at REAL,
    seeds       INTEGER,
    owned       INTEGER,
    unowned     INTEGER,
    note        TEXT
);
CREATE TABLE IF NOT EXISTS recommendation_items (
    recommendation_id TEXT PRIMARY KEY,
    run_id            INTEGER NOT NULL,
    user_key          TEXT NOT NULL,
    surface           TEXT NOT NULL,
    item_key          TEXT NOT NULL,
    rank              INTEGER NOT NULL,
    score             REAL NOT NULL,
    source            TEXT NOT NULL,
    reasons           TEXT NOT NULL,
    ranker_version    TEXT NOT NULL,
    created_at        REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS recommendation_items_user_run
    ON recommendation_items(user_key, run_id);
CREATE INDEX IF NOT EXISTS recommendation_items_created
    ON recommendation_items(created_at);
CREATE TABLE IF NOT EXISTS feedback_events (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    user_key          TEXT NOT NULL,
    asin              TEXT NOT NULL,
    action            TEXT NOT NULL,
    recommendation_id TEXT,
    occurred_at       REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS feedback_events_user_time
    ON feedback_events(user_key, occurred_at);
CREATE INDEX IF NOT EXISTS feedback_events_time
    ON feedback_events(occurred_at);
CREATE INDEX IF NOT EXISTS feedback_events_recommendation
    ON feedback_events(recommendation_id);
"""


#: One lock per ledger key, so a read-modify-write over the same rows runs once
#: at a time. SQLite serialises the statements; it does not serialise a decision
#: taken between two of them, which is what the allowance check is.
_key_locks: dict[str, threading.Lock] = {}
_key_locks_guard = threading.Lock()


def key_lock(*parts: str) -> threading.Lock:
    """The lock for one account's requests in one medium.

    Held across "is it already asked for, is there allowance, ask the backend,
    write the row". Those are four statements with three decisions between
    them, so two taps arriving together both read an unspent allowance and both
    spend it. One worker serves this application, so a lock in the process is
    the whole of the fix; a deployment that ever runs more would need the
    reservation to live in the database instead.
    """
    name = "\x00".join(parts)
    with _key_locks_guard:
        return _key_locks.setdefault(name, threading.Lock())


@contextmanager
def db():
    conn = sqlite3.connect(config.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    # Write-ahead logging, so a reader is not held behind a writer. A shelf
    # rebuild is twelve seconds of work that writes as it goes, and under the
    # rollback journal every request arriving during one waits on the lock it
    # takes. Set per connection because it is a property of the database file
    # and reasserting it is free.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init() -> None:
    Path(config.DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS meta "
                     "(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        _drop_outdated_caches(conn)
        conn.executescript(SCHEMA)
        conn.executescript(BOOK_SCHEMA)
        _add_missing_columns(conn)
    _retire_podcast_requests()
    log.info("store ready at %s", config.DB_PATH)


#: Written once the podcast requests from before podcasts were added through
#: Jellyfin have been closed. See `_retire_podcast_requests`.
PODCASTS_RETIRED = "podcast_requests_retired"

#: What an ask for a podcast still open then, or still queued, says became of
#: it.
PODCASTS_ADDED_ELSEWHERE = ("Podcasts are added in EchoFin now: Library, "
                            "Podcasts, Add a Show.")

#: `podcasts.MEDIUM`, and the per-account setting that held somebody's usual
#: choice of episodes. Spelt out because this module is read by those, and
#: the module that named the setting is gone.
_PODCAST = "podcast"
_PODCAST_EPISODES_SETTING = "PODCAST_EPISODES"


def _retire_podcast_requests() -> None:
    """Close, once, what was asked for here when podcasts were requested here.

    Podcasts are a Jellyfin feature now (Matt, 2026-10-27): a show is added in
    EchoFin, through the Jellyfin fork, and this service only recommends them.
    Every show a request here ordered is followed by the fork already, so
    nothing is asked of it; the rows here are what goes. Every podcast request,
    outstanding or arrived, is deleted, so nothing reads a podcast row the
    media registry can no longer name. An ask waiting for a keyholder is
    declined, and a queued imported row refused, both saying where shows are
    added now. Somebody's usual choice of episodes, and any podcast allowance
    or reset, are deleted.

    One transaction, taken before anything is read, so it lands whole or not
    at all: `db` closes without committing when anything raises, and start-up
    stops with the error. The marker is read inside it, so it runs once. No
    store helper is called from here: each opens its own connection, which
    would wait on this one's write lock.
    """
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM meta WHERE key=?",
                        (PODCASTS_RETIRED,)).fetchone():
            return
        now = time.time()
        requests = conn.execute(
            "DELETE FROM requests WHERE medium=?", (_PODCAST,)).rowcount
        declined = conn.execute(
            "UPDATE held_requests SET state=?, reason=?, decided_at=?, "
            "decided_by='' WHERE medium=? AND state=?",
            (HELD_DECLINED, PODCASTS_ADDED_ELSEWHERE, now, _PODCAST,
             HELD_WAITING)).rowcount
        # The two statements `unqueue` runs, for every queued podcast row at
        # once, with the outcome `imports.REFUSED` names.
        conn.execute(
            "UPDATE import_rows SET outcome='refused', outcome_detail=? "
            "WHERE (import_id, line) IN (SELECT import_id, line "
            "FROM import_queue WHERE medium=?)",
            (PODCASTS_ADDED_ELSEWHERE, _PODCAST))
        refused = conn.execute(
            "DELETE FROM import_queue WHERE medium=?", (_PODCAST,)).rowcount
        settings = conn.execute(
            "DELETE FROM user_settings WHERE name=?",
            (_PODCAST_EPISODES_SETTING,)).rowcount
        caps = conn.execute(
            "DELETE FROM account_caps WHERE medium=?", (_PODCAST,)).rowcount
        resets = conn.execute(
            "DELETE FROM allowance_resets WHERE medium=?", (_PODCAST,)).rowcount
        conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)",
                     (PODCASTS_RETIRED,
                      time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))))
    log.info("podcast requests retired: %d request(s) deleted, %d held ask(s) "
             "declined, %d queued import row(s) refused, %d episode "
             "setting(s), %d cap(s) and %d reset(s) deleted",
             requests, declined, refused, settings, caps, resets)


def _drop_outdated_caches(conn: sqlite3.Connection) -> None:
    """Throw away cached payloads written to a shape this code no longer reads.

    `CREATE TABLE IF NOT EXISTS` will not reshape a table that already exists,
    so a version bump has to DROP. Both constants carried this meaning in the
    audiobook service and the check did not survive the merge into this one --
    which made them decoration: bumping either did nothing, and a reshaped
    payload would have gone on being served for its whole TTL, 720 hours in the
    case of a product.

    Versioned apart on purpose. Reshaping a cached product must not throw away
    a similarity graph that costs one Audible request per seed per axis.
    """
    for key, version, tables in (
        ("sims_schema_version", SIMS_SCHEMA_VERSION,
         ("sims", "doc_vectors", "audible_aliases", "products")),
        ("products_schema_version", PRODUCTS_SCHEMA_VERSION, ("products",)),
        ("external_schema_version", EXTERNAL_SCHEMA_VERSION,
         ("external_facts",)),
    ):
        row = conn.execute("SELECT value FROM meta WHERE key=?",
                           (key,)).fetchone()
        try:
            current = int(row["value"]) if row else None
        except (TypeError, ValueError):
            current = None
        if current == version:
            continue
        dropped = [table for table in tables
                   if conn.execute(
                       "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                       (table,)).fetchone()]
        for table in tables:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, str(version)))
        if row is not None:
            log.info("dropped %s: %s moved from %s to %d",
                     ", ".join(tables), key, row["value"], version)
        elif dropped:
            # Loud, because this is the one path that discards a cache without
            # anybody having changed a version. A database written before this
            # check existed carries no row, and the shape of what is in it
            # cannot be known -- so it goes, and the log says why rather than
            # leaving a cold first shelf looking like a fault.
            log.warning("dropped %s: no %s recorded, so what was cached could "
                        "not be trusted to match this code",
                        ", ".join(sorted(dropped)), key)


#: Columns added to `requests` after the first release. `CREATE TABLE IF NOT
#: EXISTS` will not reshape a table that is already there, so a new column has
#: to be added by name. Each carries its own default, so existing rows read as
#: something rather than as null.
_LATER_COLUMNS = (("authors", "TEXT NOT NULL DEFAULT ''"),
                  # Series only: which seasons were asked for, in the short
                  # form `seasons.decode` reads. Empty on every row from before
                  # the choice existed, which were all asked for whole.
                  ("seasons", "TEXT NOT NULL DEFAULT ''"),
                  # The picture and blurb a request is shown with. Empty on
                  # every row from before they were kept.
                  ("image_url", "TEXT NOT NULL DEFAULT ''"),
                  ("overview", "TEXT NOT NULL DEFAULT ''"),
                  # Podcasts only, from when they were asked for here: how
                  # much of one was asked for. Nothing writes it now; it stays
                  # so an older image can read the ledger.
                  ("episodes", "TEXT NOT NULL DEFAULT ''"),
                  # Which daily allowance this request was charged to: empty
                  # for the ordinary one, IMPORT_POOL for an imported list.
                  # Its `cost` is counted against that one and no other.
                  ("allowance", "TEXT NOT NULL DEFAULT ''"),
                  # 1 while `cost` is a hold: an imported album or artist is
                  # charged an estimate until buskarr has said how many songs
                  # it added, and then that number. 0 on everything else.
                  ("provisional", "INTEGER NOT NULL DEFAULT 0"),
                  # Only an authenticated, individual book submission can
                  # supply this evidence. Never infer it for existing rows.
                  ("direct_book_request_id", "TEXT NOT NULL DEFAULT ''"))

#: The `allowance` of a request that came from an imported list.
IMPORT_POOL = "import"
#: The `allowance` of a request a keyholder approved past the asker's limit.
#: Recorded at no cost: it was somebody's decision to allow it, and charging it
#: would quietly shrink the asker's next day.
APPROVED_POOL = "approved"

#: Longest blurb kept on a request. A catalogue blurb runs to a paragraph or
#: two; this bounds what a client-supplied one can cost the ledger.
MAX_OVERVIEW_LENGTH = 4000

#: Longest reason a keyholder's no is kept with. A sentence or two; this
#: bounds what a client-supplied one can cost the table.
MAX_REASON_LENGTH = 500


def _add_missing_columns(conn: sqlite3.Connection) -> None:
    present = {row["name"] for row in conn.execute("PRAGMA table_info(requests)")}
    for name, declaration in _LATER_COLUMNS:
        if name not in present:
            conn.execute(f"ALTER TABLE requests ADD COLUMN {name} {declaration}")
            log.info("added requests.%s", name)


#: Written once the ledger's `user_key` column holds Jellyfin account ids.
USER_KEY_SCHEME = "user_key_scheme"


def user_key_scheme() -> str:
    with db() as conn:
        row = conn.execute(
            "SELECT value FROM meta WHERE key=?", (USER_KEY_SCHEME,)).fetchone()
    return row["value"] if row else "name"


def set_user_key_scheme(scheme: str) -> None:
    with db() as conn:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                     (USER_KEY_SCHEME, scheme))


def nothing_to_rekey() -> bool:
    """Whether any user-scoped table holds a row at all.

    Asked at startup, because the migration onto account ids is fatal when
    Jellyfin cannot be reached and a fresh install has nothing to migrate. A
    first `docker compose up` where Jellyfin is not up yet -- the ordinary
    ordering on a single box -- used to crash-loop the container on a
    rekeying of zero rows.

    Every table, not just `requests`. Asking about that one alone meant an
    account with a shelf, a dismissal or a run and no outstanding request took
    the fresh-install path: the marker was written, the migration never ran,
    and their recommendations stayed under a display name nothing would look
    for again.
    """
    with db() as conn:
        return not any(
            conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
            for table in USER_SCOPED_TABLES)


#: Every table whose `user_key` names an account. All of them move together in
#: the rekeying below: leaving one behind would rekey somebody's requests and
#: not their shelf, so their list would read empty while their recommendations
#: stayed put -- a half-migrated account is harder to notice than an
#: unmigrated one.
USER_SCOPED_TABLES = ("requests", "submitted", "dismissed", "runs",
                      "recommendation_items", "feedback_events", "shelves",
                      "held_requests", "followed_series", "description_asks",
                      "taste_marks", "request_troubles")


def rekey_users(name_to_id: dict[str, str]) -> int:
    """Move the ledger from casefolded display names onto account ids.

    Run once, from the service's startup, because it needs Jellyfin to say
    which id each name belongs to and the store cannot ask.

    Rows whose name no longer matches an account are left alone and logged:
    the account may be renamed back, and throwing away somebody's outstanding
    requests to tidy a key is a worse answer than leaving them where they are.

    - Parameter name_to_id: casefolded display name to Jellyfin account id.
    - Returns: how many rows moved.
    """
    moved = 0
    with db() as conn:
        if conn.execute("SELECT value FROM meta WHERE key=?",
                        (USER_KEY_SCHEME,)).fetchone():
            return 0
        unmatched: set[str] = set()
        for table in USER_SCOPED_TABLES:
            existing = {row["user_key"] for row in conn.execute(
                f"SELECT DISTINCT user_key FROM {table}")}
            for key in sorted(existing):
                item_id = name_to_id.get(key)
                if item_id is None:
                    if key not in name_to_id.values():
                        unmatched.add(key)
                    continue
                # OR REPLACE rather than a plain UPDATE: `shelves` is keyed on
                # user_key alone, so an account that already has an id-keyed
                # row would otherwise fail the whole migration on a conflict.
                # A direct request belongs to the account that submitted it.
                assignment = "user_key=?"
                if table == "requests" and key != item_id:
                    assignment += ", direct_book_request_id=''"
                cur = conn.execute(
                    f"UPDATE OR REPLACE {table} SET {assignment} WHERE user_key=?",
                    (item_id, key))
                moved += cur.rowcount
        for key in sorted(unmatched):
            log.warning("rows for %r match no Jellyfin account; "
                        "left as they are", key)
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                     (USER_KEY_SCHEME, "id"))
    log.info("ledger rekeyed onto account ids, %d row(s) moved", moved)
    return moved


def record(user_key: str, medium: str, item_key: str, unit: str,
           title: str, year: str, cost: int, backend_id: str,
           authors: str = "", seasons: str = "", image_url: str = "",
           overview: str = "", allowance: str = "",
           provisional: bool = False, *, direct_book: bool = False) -> bool:
    """Write down that this account asked for this thing. True when it is new.

    An existing row is left alone rather than refreshed. Asking twice must not
    restart the clock that decides when "on its way" becomes "still looking",
    or a request could be kept looking new indefinitely by tapping it again --
    nor spend a second day's allowance on the same thing.

    `provisional` says `cost` is a hold, to be replaced by `settle_charge`.
    `direct_book` comes from the submission path, never the submitted data.
    The ID survives a repeat and goes away with the row on cancellation.
    """
    direct_id = ""
    if (direct_book is True and medium == unit == "book" and not provisional
            and not allowance and user_key.strip() and item_key.strip()):
        direct_id = uuid4().hex
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO requests (user_key, medium, item_key, unit, title, "
            "year, cost, backend_id, authors, seasons, image_url, overview, "
            "allowance, provisional, requested_at, direct_book_request_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (user_key, medium, item_key) DO NOTHING",
            (user_key, medium, item_key, unit, title, year, cost, backend_id,
             authors, seasons, image_url, overview[:MAX_OVERVIEW_LENGTH],
             allowance, int(provisional), time.time(), direct_id))
    return cur.rowcount > 0


def provisional_charges(since: float) -> list[sqlite3.Row]:
    """Charges still held at an estimate, asked for since `since`."""
    with db() as conn:
        return conn.execute(
            "SELECT * FROM requests WHERE provisional=1 AND requested_at >= ? "
            "ORDER BY requested_at", (since,)).fetchall()


def settle_charge(user_key: str, medium: str, item_key: str, cost: int) -> bool:
    """Replace a held charge with what the request really cost. True if it was held."""
    with db() as conn:
        cur = conn.execute(
            "UPDATE requests SET cost=?, provisional=0 WHERE user_key=? AND "
            "medium=? AND item_key=? AND provisional=1",
            (cost, user_key, medium, item_key))
    return cur.rowcount > 0


def outstanding_titles(medium: str) -> list[str]:
    """The titles of everything anybody is still waiting on, for one medium.

    Beside `outstanding_item_keys` because an audiobook key is one
    marketplace's ASIN, and a series listing from the other store names the
    same book under another: matched on key alone, a book on order read as a
    gap and was asked for again (2026-09-24).
    """
    with db() as conn:
        rows = conn.execute(
            "SELECT DISTINCT title FROM requests "
            "WHERE medium=? AND fulfilled_at IS NULL AND title != ''",
            (medium,)).fetchall()
    return [row["title"] for row in rows]


def outstanding_item_keys(medium: str) -> set[str]:
    """Everything anybody is still waiting on, for one medium.

    Household-wide on purpose: it is used to keep a thing already on order out
    of a recommendation shelf, and whoever asked for it is beside the point.
    """
    with db() as conn:
        rows = conn.execute(
            "SELECT DISTINCT item_key FROM requests "
            "WHERE medium=? AND fulfilled_at IS NULL", (medium,)).fetchall()
    return {row["item_key"] for row in rows}


def get(user_key: str, medium: str, item_key: str) -> sqlite3.Row | None:
    with db() as conn:
        return conn.execute(
            "SELECT * FROM requests WHERE user_key=? AND medium=? AND item_key=?",
            (user_key, medium, item_key)).fetchone()


def active(user_key: str, medium: str | None = None,
           arrived_since: float = 0.0) -> list[sqlite3.Row]:
    """This account's requests worth showing: outstanding, plus just-arrived.

    An arrival is the news. Dropping a request the moment its film lands means
    the only way to learn it landed is to notice it missing, so a fulfilled
    row stays visible for a while and then falls off by itself.
    """
    sql = ("SELECT * FROM requests WHERE user_key=? "
           "AND (fulfilled_at IS NULL OR fulfilled_at >= ?)")
    args: list = [user_key, arrived_since]
    if medium:
        sql += " AND medium=?"
        args.append(medium)
    with db() as conn:
        return list(conn.execute(sql + " ORDER BY requested_at DESC", args))


def outstanding_keys(user_key: str, medium: str) -> set[str]:
    """Item keys this account is still waiting on, for one medium."""
    with db() as conn:
        rows = conn.execute(
            "SELECT item_key FROM requests WHERE user_key=? AND medium=? "
            "AND fulfilled_at IS NULL", (user_key, medium)).fetchall()
    return {row["item_key"] for row in rows}


def spent_today(user_key: str, medium: str, since: float,
                pool: str = "") -> int:
    """Allowance this account has used on this medium since `since`.

    Sums `cost`, not rows: an artist and a single track are both one row and
    are not the same request, which is the whole reason the column exists.
    `pool` is which allowance: the ordinary one, or IMPORT_POOL. Each counts
    only the requests charged to it, so an imported list never spends the
    requests somebody has for asking one at a time.

    The window starts at the later of `since` and this account's last reset,
    so giving somebody their requests back does not also reach backwards past
    the day boundary and hand them the previous one.
    """
    with db() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(cost), 0) AS spent FROM requests "
            "WHERE user_key=? AND medium=? AND allowance=? AND requested_at >= MAX(?, "
            "  COALESCE((SELECT reset_at FROM allowance_resets "
            "            WHERE user_key=? AND medium=?), 0))",
            (user_key, medium, pool, since, user_key, medium)).fetchone()
    return int(row["spent"] or 0)


def oldest_charge(user_key: str, medium: str, since: float,
                  pool: str) -> float | None:
    """When the oldest request still counted against an allowance was made.

    Its cost comes back a day after that, which is the soonest anything
    waiting on the allowance could go in.
    """
    with db() as conn:
        row = conn.execute(
            "SELECT MIN(requested_at) AS at FROM requests "
            "WHERE user_key=? AND medium=? AND allowance=? AND cost > 0 "
            "AND requested_at >= MAX(?, "
            "  COALESCE((SELECT reset_at FROM allowance_resets "
            "            WHERE user_key=? AND medium=?), 0))",
            (user_key, medium, pool, since, user_key, medium)).fetchone()
    return row["at"] if row and row["at"] is not None else None


def reset_allowance(user_key: str, medium: str, at: float | None = None) -> float:
    """Give this account its day's requests back on one medium. Returns when.

    Only ever moves forward. A reset is "everything before now is forgiven",
    and one written with an earlier time than the last would un-forgive
    requests that a previous reset had already cleared.
    """
    when = time.time() if at is None else at
    with db() as conn:
        conn.execute(
            "INSERT INTO allowance_resets (user_key, medium, reset_at) "
            "VALUES (?,?,?) ON CONFLICT (user_key, medium) DO UPDATE SET "
            "reset_at=MAX(reset_at, excluded.reset_at)",
            (user_key, medium, when))
        row = conn.execute(
            "SELECT reset_at FROM allowance_resets WHERE user_key=? AND medium=?",
            (user_key, medium)).fetchone()
    return float(row["reset_at"])


def daily_cap(user_key: str, medium: str, configured: int) -> int:
    """This account's allowance on one medium: its own where it has one.

    Here rather than in a caller because there are two request paths -- the
    shared one and the book engine's, which keeps its own allowance
    arithmetic -- and a rule each of them spells out separately is a rule they
    can disagree about. `capabilities` publishing one number while the other
    path refuses on a different one is the whole failure this exists to stop.
    """
    override = cap_override(user_key, medium)
    return configured if override is None else override


def cap_override(user_key: str, medium: str) -> int | None:
    """This account's own daily cap on one medium, or None to use the setting."""
    with db() as conn:
        row = conn.execute(
            "SELECT daily_cap FROM account_caps WHERE user_key=? AND medium=?",
            (user_key, medium)).fetchone()
    return int(row["daily_cap"]) if row else None


def cap_overrides(user_key: str = "") -> dict[tuple[str, str], int]:
    """Every stored cap, or one account's, keyed `(user_key, medium)`.

    One query because the page that shows this draws a whole household against
    every medium, and asking per cell is ten accounts times four media.
    """
    sql = "SELECT user_key, medium, daily_cap FROM account_caps"
    args: tuple = ()
    if user_key:
        sql += " WHERE user_key=?"
        args = (user_key,)
    with db() as conn:
        rows = conn.execute(sql, args).fetchall()
    return {(r["user_key"], r["medium"]): int(r["daily_cap"]) for r in rows}


def set_cap(user_key: str, medium: str, daily_cap: int) -> None:
    """Give this account its own daily cap on one medium.

    Refuses a negative for the reason `config._int` does: below zero has no
    meaning here, and it would read as an allowance of nothing while looking
    like a number somebody chose.
    """
    if daily_cap < 0:
        raise ValueError(f"a daily cap cannot be negative, and is {daily_cap}")
    with db() as conn:
        conn.execute(
            "INSERT INTO account_caps (user_key, medium, daily_cap, set_at) "
            "VALUES (?,?,?,?) ON CONFLICT (user_key, medium) DO UPDATE SET "
            "daily_cap=excluded.daily_cap, set_at=excluded.set_at",
            (user_key, medium, int(daily_cap), time.time()))


def clear_cap(user_key: str, medium: str) -> bool:
    """Put this account back on the configured cap. True if it had its own."""
    with db() as conn:
        return conn.execute(
            "DELETE FROM account_caps WHERE user_key=? AND medium=?",
            (user_key, medium)).rowcount > 0


def mark_arrived(user_key: str, medium: str, item_keys: set[str]) -> set[str]:
    """Close the requests whose media are now in the library. Returns those this closed.

    Two readers can find the same request arrived side by side -- the pass, the
    quick look, the person opening their list -- and each then closes it. Only
    the one whose update closed a request gets its key back, so an arrival is
    told once, by whoever settled it.
    """
    if not item_keys:
        return set()
    now = time.time()
    closed = set()
    with db() as conn:
        for key in item_keys:
            if conn.execute(
                    "UPDATE requests SET fulfilled_at=? "
                    "WHERE user_key=? AND medium=? AND item_key=? "
                    "AND fulfilled_at IS NULL",
                    (now, user_key, medium, key)).rowcount:
                closed.add(key)
    return closed


def forget(user_key: str, medium: str, item_key: str) -> bool:
    """Take one request off this account's list. True if there was one."""
    with db() as conn:
        cur = conn.execute(
            "DELETE FROM requests WHERE user_key=? AND medium=? AND item_key=?",
            (user_key, medium, item_key))
    return cur.rowcount > 0


def backend_for(medium: str, item_key: str) -> str:
    """A backend row created by this service, if another account still holds it."""
    with db() as conn:
        row = conn.execute(
            "SELECT backend_id FROM requests WHERE medium=? AND item_key=? "
            "AND backend_id != '' LIMIT 1", (medium, item_key)).fetchone()
    return str(row["backend_id"]) if row else ""


def release(user_key: str, medium: str,
            item_key: str) -> tuple[bool, set[str]]:
    """Drop this account's request and say who else is still waiting on it.

    One transaction, because these used to be two statements with a decision
    between them. Two accounts cancelling the same thing at the same moment
    each read the other as still waiting, so each left the acquisition running
    and each deleted its own row -- and nothing pointed at it afterwards. The
    row in Radarr, Sonarr or Listenarr then ran on with no ledger entry to
    explain it or ever call it off.

    `BEGIN IMMEDIATE` rather than the default deferred transaction: the write
    lock has to be held from before the read, or the second caller reads a row
    the first is about to delete.

    - Returns: (whether there was a row to drop, the other accounts still
      outstanding on the same thing).
    """
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        existed = conn.execute(
            "SELECT 1 FROM requests WHERE user_key=? AND medium=? AND item_key=?",
            (user_key, medium, item_key)).fetchone() is not None
        if existed:
            conn.execute(
                "DELETE FROM requests "
                "WHERE user_key=? AND medium=? AND item_key=?",
                (user_key, medium, item_key))
        others = {row["user_key"] for row in conn.execute(
            "SELECT user_key FROM requests WHERE medium=? AND item_key=? "
            "AND fulfilled_at IS NULL", (medium, item_key))}
    return existed, others - {user_key}


def waiting(medium: str, item_key: str) -> set[str]:
    """Every account still waiting on this, whoever is asking.

    `others_waiting` excludes the caller, which is the right question for "may
    I cancel my own row". This is the question a deletion asks: the file has
    gone for the whole household, and one unfulfilled row anywhere means
    somebody is owed an acquisition that must keep running.
    """
    with db() as conn:
        rows = conn.execute(
            "SELECT user_key FROM requests WHERE medium=? AND item_key=? "
            "AND fulfilled_at IS NULL", (medium, item_key)).fetchall()
    return {row["user_key"] for row in rows}


def drop_settled(medium: str, item_key: str) -> int:
    """Erase every settled ledger row for one thing. Returns how many went.

    Settled only -- an unfulfilled row is somebody's outstanding request and
    deleting it would take away the allowance they spent as well as the row.
    The caller checks `waiting` first and does not get here while any exist;
    the WHERE clause repeats the condition anyway, because this is the one
    statement in the file that reaches across accounts.
    """
    with db() as conn:
        cur = conn.execute(
            "DELETE FROM requests WHERE medium=? AND item_key=? "
            "AND fulfilled_at IS NOT NULL", (medium, item_key))
    return cur.rowcount


def settled_rows(medium: str) -> list[sqlite3.Row]:
    """Every arrived request for one medium, across accounts.

    Books are matched on title and author rather than on a key -- the ASIN a
    book was asked for is not the one it arrives under -- so the book path has
    to look at the rows themselves rather than ask about a key it can build.
    """
    with db() as conn:
        return list(conn.execute(
            "SELECT * FROM requests WHERE medium=? AND fulfilled_at IS NOT NULL",
            (medium,)))


def others_waiting(user_key: str, medium: str, item_key: str) -> set[str]:
    """Other accounts still outstanding on the same thing.

    Cancelling calls an acquisition off, and the row in Radarr or Sonarr
    belongs to the household rather than to whoever asked last. This is what
    stops one person's change of mind deleting somebody else's film.
    """
    with db() as conn:
        rows = conn.execute(
            "SELECT user_key FROM requests WHERE medium=? AND item_key=? "
            "AND user_key<>? AND fulfilled_at IS NULL",
            (medium, item_key, user_key)).fetchall()
    return {row["user_key"] for row in rows}


# --- Asks waiting for a keyholder ---------------------------------------------

#: A held ask nobody has answered yet.
HELD_WAITING = "waiting"
#: A held ask a keyholder said no to. Kept for the asker to read, then pruned.
HELD_DECLINED = "declined"


def hold(user_key: str, medium: str, item_key: str, unit: str, title: str,
         year: str, image_url: str, overview: str, hit: dict,
         choice: str) -> bool:
    """Keep an ask past the allowance for a keyholder. True when it is new.

    Asking again for something already waiting leaves it as it is, so the
    clock that orders the keyholder's list is not restarted by a second tap.
    A declined one asked for again is waiting again, from now, with the old
    answer cleared: somebody asking twice is somebody who still wants it.
    """
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO held_requests (user_key, medium, item_key, unit, "
            "title, year, image_url, overview, hit, choice, state, asked_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (user_key, medium, item_key) DO UPDATE SET "
            "unit=excluded.unit, title=excluded.title, year=excluded.year, "
            "image_url=excluded.image_url, overview=excluded.overview, "
            "hit=excluded.hit, choice=excluded.choice, state=excluded.state, "
            "asked_at=excluded.asked_at, reason='', decided_at=NULL, "
            "decided_by='' WHERE held_requests.state<>?",
            (user_key, medium, item_key, unit, title, year, image_url,
             overview[:MAX_OVERVIEW_LENGTH], json.dumps(hit), choice,
             HELD_WAITING, time.time(), HELD_WAITING))
    return cur.rowcount > 0


def held(user_key: str, medium: str, item_key: str) -> sqlite3.Row | None:
    """This account's held ask for one thing, waiting or declined, or None."""
    with db() as conn:
        return conn.execute(
            "SELECT * FROM held_requests "
            "WHERE user_key=? AND medium=? AND item_key=?",
            (user_key, medium, item_key)).fetchone()


def held_for(user_key: str, medium: str | None = None,
             declined_since: float = 0.0) -> list[sqlite3.Row]:
    """This account's held asks worth showing it: waiting, plus recent noes."""
    sql = ("SELECT * FROM held_requests WHERE user_key=? AND "
           "(state=? OR (state=? AND decided_at >= ?))")
    args: list = [user_key, HELD_WAITING, HELD_DECLINED, declined_since]
    if medium:
        sql += " AND medium=?"
        args.append(medium)
    with db() as conn:
        return list(conn.execute(sql + " ORDER BY asked_at DESC", args))


def waiting_on(medium: str, item_key: str) -> list[sqlite3.Row]:
    """Every account's waiting ask for one thing, the earliest first."""
    with db() as conn:
        return list(conn.execute(
            "SELECT * FROM held_requests WHERE medium=? AND item_key=? "
            "AND state=? ORDER BY asked_at", (medium, item_key, HELD_WAITING)))


def all_waiting() -> list[sqlite3.Row]:
    """Every waiting ask in the household, the earliest first."""
    with db() as conn:
        return list(conn.execute(
            "SELECT * FROM held_requests WHERE state=? ORDER BY asked_at",
            (HELD_WAITING,)))


def waiting_count() -> int:
    """How many different things are waiting for a keyholder."""
    with db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM (SELECT DISTINCT medium, item_key "
            "FROM held_requests WHERE state=?)", (HELD_WAITING,)).fetchone()
    return int(row["n"] or 0)


def rewrite_held_hit(user_key: str, medium: str, item_key: str,
                     hit: dict) -> bool:
    """Replace what a waiting ask carries, keeping its place in the queue.

    For a book series that went through in part: the rest of it still waits,
    from when it was first asked for. Only a waiting ask is touched, so this
    can never bring back one somebody has answered or withdrawn meanwhile.
    """
    with db() as conn:
        return conn.execute(
            "UPDATE held_requests SET hit=? "
            "WHERE user_key=? AND medium=? AND item_key=? AND state=?",
            (json.dumps(hit), user_key, medium, item_key,
             HELD_WAITING)).rowcount > 0


def drop_held(user_key: str, medium: str, item_key: str) -> bool:
    """Take one held ask away, whatever its state. True if there was one."""
    with db() as conn:
        return conn.execute(
            "DELETE FROM held_requests "
            "WHERE user_key=? AND medium=? AND item_key=?",
            (user_key, medium, item_key)).rowcount > 0


def decline_held(medium: str, item_key: str, reason: str,
                 decided_by: str) -> list[str]:
    """Say no to every waiting ask for one thing. Returns whose they were."""
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        keys = [row["user_key"] for row in conn.execute(
            "SELECT user_key FROM held_requests "
            "WHERE medium=? AND item_key=? AND state=?",
            (medium, item_key, HELD_WAITING))]
        conn.execute(
            "UPDATE held_requests SET state=?, reason=?, decided_at=?, "
            "decided_by=? WHERE medium=? AND item_key=? AND state=?",
            (HELD_DECLINED, reason[:MAX_REASON_LENGTH], time.time(),
             decided_by, medium, item_key, HELD_WAITING))
    return keys


def follow_series(user_key: str, series: str, anchor_item_id: str,
                  title: str, known: list[str]) -> bool:
    """Start following a series for one account, or refresh it. True when new.

    Asking again for a series already followed keeps when it was first
    followed, takes the newer anchor and name where there is one, and adds
    what is published now to what was known: everything published at the time
    of an ask is that ask's business, not a new book's.
    """
    now = time.time()
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT known FROM followed_series WHERE user_key=? AND series=?",
            (user_key, series)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO followed_series (user_key, series, anchor_item_id, "
                "title, known, followed_at, checked_at) VALUES (?,?,?,?,?,?,?)",
                (user_key, series, anchor_item_id, title,
                 json.dumps(sorted(set(known))), now, now))
            return True
        merged = set(_known(row["known"])) | set(known)
        conn.execute(
            "UPDATE followed_series SET anchor_item_id=CASE WHEN ?<>'' THEN ? "
            "ELSE anchor_item_id END, title=CASE WHEN ?<>'' THEN ? ELSE title END, "
            "known=?, checked_at=? WHERE user_key=? AND series=?",
            (anchor_item_id, anchor_item_id, title, title,
             json.dumps(sorted(merged)), now, user_key, series))
    return False


def _known(raw: str) -> list[str]:
    try:
        found = json.loads(raw or "[]")
    except ValueError:
        return []
    return [key for key in found if isinstance(key, str)] if isinstance(found, list) else []


def followed(user_key: str | None = None) -> list[dict]:
    """The series followed, by everybody or by one account, oldest first."""
    sql = "SELECT * FROM followed_series"
    args: tuple = ()
    if user_key is not None:
        sql += " WHERE user_key=?"
        args = (user_key,)
    with db() as conn:
        rows = conn.execute(sql + " ORDER BY followed_at", args).fetchall()
    return [{**dict(row), "known": _known(row["known"])} for row in rows]


def follows_due(checked_before: float) -> list[dict]:
    """The follows last looked at before `checked_before`, longest ago first."""
    with db() as conn:
        rows = conn.execute(
            "SELECT * FROM followed_series WHERE checked_at < ? "
            "ORDER BY checked_at", (checked_before,)).fetchall()
    return [{**dict(row), "known": _known(row["known"])} for row in rows]


def series_checked(user_key: str, series: str, known: list[str]) -> bool:
    """Record a look at a followed series and what it found published."""
    with db() as conn:
        return conn.execute(
            "UPDATE followed_series SET known=?, checked_at=? "
            "WHERE user_key=? AND series=?",
            (json.dumps(sorted(set(known))), time.time(), user_key,
             series)).rowcount > 0


def unfollow_series(user_key: str, series: str) -> bool:
    """Stop following a series for one account. True if it was followed."""
    with db() as conn:
        return conn.execute(
            "DELETE FROM followed_series WHERE user_key=? AND series=?",
            (user_key, series)).rowcount > 0


def prune_declined(before: float) -> int:
    """Forget the noes nobody needs to read any more. Returns how many went."""
    with db() as conn:
        return conn.execute(
            "DELETE FROM held_requests WHERE state=? AND decided_at < ?",
            (HELD_DECLINED, before)).rowcount


def ask_description(user_key: str, item_id: str, title: str) -> None:
    """Remember that this account asked for this title's audio description.

    Asking again for one already remembered starts its wait over and takes the
    newer name, and never adds a second row: one ask is one notice.
    """
    with db() as conn:
        conn.execute(
            "INSERT INTO description_asks (user_key, item_id, title, asked_at) "
            "VALUES (?,?,?,?) ON CONFLICT (user_key, item_id) DO UPDATE SET "
            "title=excluded.title, asked_at=excluded.asked_at",
            (user_key, item_id, title, time.time()))


def description_asks(user_key: str) -> list[sqlite3.Row]:
    """The titles this account is waiting to hear are described, oldest ask first."""
    with db() as conn:
        return conn.execute(
            "SELECT * FROM description_asks WHERE user_key=? ORDER BY asked_at",
            (user_key,)).fetchall()


def drop_description_ask(user_key: str, item_id: str,
                         asked_at: float | None = None) -> bool:
    """Stop waiting on one title for one account. True if it was waited on.

    Given `asked_at`, only the ask made then: one made again while describarr
    was being asked about the old one is a new ask, and an answer about the
    old one says nothing about it.
    """
    sql = "DELETE FROM description_asks WHERE user_key=? AND item_id=?"
    args: tuple = (user_key, item_id)
    if asked_at is not None:
        sql += " AND asked_at=?"
        args += (asked_at,)
    with db() as conn:
        return conn.execute(sql, args).rowcount > 0


def prune_description_asks(before: float) -> int:
    """Forget the asks for a description made before `before`. Returns how many."""
    with db() as conn:
        return conn.execute(
            "DELETE FROM description_asks WHERE asked_at < ?",
            (before,)).rowcount


#: How long a download no tool reports any more is remembered. Long enough to
#: outlast an acquisition tool being down for a weekend.
DOWNLOAD_PROGRESS_KEEP_DAYS = 7


def observe_downloads(amounts: dict[str, int], now: float) -> dict[str, float]:
    """Since when each of these downloads has stood at the amount given.

    `amounts` is how far each download in flight has got, under a key naming
    the tool and the tool's own id for it. A download seen for the first time,
    or seen to have moved, counts from `now`: nothing is called stuck on a
    first look, only on having been seen standing still. Returns when each
    key's amount last changed.

    Downloads no tool has reported for DOWNLOAD_PROGRESS_KEEP_DAYS are
    forgotten.
    """
    forget_before = now - DOWNLOAD_PROGRESS_KEEP_DAYS * 24 * 3600
    with db() as conn:
        # The right-hand sides read the row as it was, so `changed_at` compares
        # the stored amount, not the one being written beside it.
        #
        # Two readers can overlap (a list's refresh and the regular pass), and
        # the slower can write an older amount after a newer one, which reads
        # as the download moving. Left so, deliberately: that needs a download
        # that moved while both were reading, so it can only start a stuck
        # clock again once, late by about one reading's gap, and a download
        # that has truly stood still gives every reader the same amount.
        # Ordering by `seen_at` would not close it either: `now` is taken after
        # a tool's reads, so the reader holding the older amount can carry the
        # newer time.
        conn.executemany(
            "INSERT INTO download_progress (download_key, amount, changed_at, "
            "seen_at) VALUES (?,?,?,?) ON CONFLICT (download_key) DO UPDATE SET "
            "changed_at=CASE WHEN amount=excluded.amount THEN changed_at "
            "ELSE excluded.changed_at END, "
            "amount=excluded.amount, seen_at=excluded.seen_at",
            [(key, amount, now, now) for key, amount in amounts.items()])
        conn.execute("DELETE FROM download_progress WHERE seen_at < ?",
                     (forget_before,))
        found = {}
        for key in amounts:
            row = conn.execute(
                "SELECT changed_at FROM download_progress WHERE download_key=?",
                (key,)).fetchone()
            if row is not None:
                found[key] = row["changed_at"]
    return found


def waiting_requests(user_keys: list[str]) -> list[sqlite3.Row]:
    """Every request of these accounts that has not reached the library yet."""
    if not user_keys:
        return []
    marks = ",".join("?" * len(user_keys))
    with db() as conn:
        return list(conn.execute(
            "SELECT user_key, medium, item_key, title, allowance FROM requests "
            f"WHERE fulfilled_at IS NULL AND user_key IN ({marks}) "
            "ORDER BY requested_at", user_keys))


def troubles_told(user_key: str) -> set[tuple[str, str, str]]:
    """(medium, item key, phase) for each trouble this account was told of."""
    with db() as conn:
        rows = conn.execute(
            "SELECT medium, item_key, phase FROM request_troubles "
            "WHERE user_key=?", (user_key,)).fetchall()
    return {(row["medium"], row["item_key"], row["phase"]) for row in rows}


def record_troubles_told(user_key: str,
                         told: list[tuple[str, str, str]]) -> None:
    """Remember that this account was told of these, as `troubles_told` gives them."""
    now = time.time()
    with db() as conn:
        conn.executemany(
            "INSERT OR IGNORE INTO request_troubles "
            "(user_key, medium, item_key, phase, told_at) "
            "VALUES (?,?,?,?,?)",
            [(user_key, *entry, now) for entry in told])


def waiting_to_search_again(media: tuple[str, ...]) -> list[sqlite3.Row]:
    """Each film or series somebody asked for themselves and is still waiting on.

    One row per thing, however many are waiting on it: `medium`, `item_key`,
    `title`, the earliest `requested_at`, and the `searches` made since and
    when the last was (`searched_at`), 0 and None before the first. A row of
    an imported list does not count: a list of hundreds searched for every
    week is not a handful.
    """
    if not media:
        return []
    marks = ",".join("?" * len(media))
    with db() as conn:
        return list(conn.execute(
            "SELECT r.medium, r.item_key, MIN(r.title) AS title, "
            "MIN(r.requested_at) AS requested_at, "
            "COALESCE(s.searches, 0) AS searches, s.searched_at "
            "FROM requests r LEFT JOIN research s "
            "ON s.medium=r.medium AND s.item_key=r.item_key "
            f"WHERE r.fulfilled_at IS NULL AND r.allowance != ? AND r.medium IN ({marks}) "
            "GROUP BY r.medium, r.item_key ORDER BY MIN(r.requested_at)",
            (IMPORT_POOL, *media)))


def record_search_again(medium: str, item_key: str, now: float) -> None:
    """Count one more search for a waiting film or series, made at `now`."""
    with db() as conn:
        conn.execute(
            "INSERT INTO research (medium, item_key, searches, searched_at) "
            "VALUES (?,?,1,?) ON CONFLICT (medium, item_key) DO UPDATE SET "
            "searches=searches+1, searched_at=excluded.searched_at",
            (medium, item_key, now))


def forget_searches_again() -> int:
    """Forget the searches for what nobody is waiting on any more, as
    `waiting_to_search_again` counts them. Returns how many.

    Asked for again later, it is a new request, searched for on the schedule
    from the start, even where an imported list still has it.
    """
    with db() as conn:
        return conn.execute(
            "DELETE FROM research WHERE NOT EXISTS ("
            "SELECT 1 FROM requests WHERE requests.medium=research.medium "
            "AND requests.item_key=research.item_key "
            "AND requests.fulfilled_at IS NULL AND requests.allowance != ?)",
            (IMPORT_POOL,)).rowcount


def forget_settled_troubles() -> int:
    """Forget what was told about requests no longer waiting. Returns how many.

    Arrived, cancelled or gone, a request has nothing more to go wrong, and
    asked for again it is a new request whose troubles are news.
    """
    with db() as conn:
        return conn.execute(
            "DELETE FROM request_troubles WHERE NOT EXISTS ("
            "SELECT 1 FROM requests WHERE requests.user_key=request_troubles.user_key "
            "AND requests.medium=request_troubles.medium "
            "AND requests.item_key=request_troubles.item_key "
            "AND requests.fulfilled_at IS NULL)").rowcount



# --- The audiobook engine's caches -------------------------------------------
#
# Moved here wholesale when the two services became one. Every one of these is
# disposable: a cold cache costs Audible requests and a slow first shelf, not
# a wrong answer. They are kept in the same file as the ledger because they
# are scoped to the same accounts and there is no second thing to back up.


def _sims_key(asin: str, axis: str) -> str:
    """Cache key. The axis is part of it: one ASIN has a different neighbour
    set per `similarity_type`, and keying on the ASIN alone collides across
    axes."""
    return f"{asin}:{axis}"


def shelf_keys() -> list[str]:
    """Accounts with a persisted shelf, which is to say every account that has
    ever asked for one. Upkeep works from this rather than from the Jellyfin
    account list: nobody wants a shelf built for a household member who has
    never opened the feature."""
    with db() as conn:
        return [row["user_key"] for row in
                conn.execute("SELECT user_key FROM shelves ORDER BY user_key")]


def get_shelf(user_key: str) -> tuple[dict, float] | None:
    """The last shelf computed for this account, and when, or None.

    Kept because the in-memory cache dies with the process and rebuilding
    costs twelve seconds, nine of which is one Jellyfin listing. A restart
    used to hand that bill to whoever opened the screen next.
    """
    with db() as conn:
        row = conn.execute(
            "SELECT payload, computed_at FROM shelves WHERE user_key=?",
            (user_key,)).fetchone()
    if not row:
        return None
    try:
        data = json.loads(row["payload"])
    except ValueError:
        return None
    return data, row["computed_at"]


def put_shelf(user_key: str, data: dict) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO shelves(user_key,payload,computed_at) VALUES(?,?,?) "
            "ON CONFLICT(user_key) DO UPDATE SET payload=excluded.payload, "
            "computed_at=excluded.computed_at",
            (user_key, json.dumps(data, default=list), time.time()))


def forget_shelf(user_key: str | None = None) -> None:
    """Drop the persisted shelf, so an invalidation is not undone from disk."""
    with db() as conn:
        if user_key is None:
            conn.execute("DELETE FROM shelves")
        else:
            conn.execute("DELETE FROM shelves WHERE user_key=?", (user_key,))


def get_product(asin: str):
    """One cached Audible product, or None if absent or stale."""
    cutoff = time.time() - config.PRODUCT_TTL_HOURS * 3600
    with db() as conn:
        row = conn.execute(
            "SELECT payload FROM products WHERE asin=? AND fetched_at>?",
            (asin, cutoff)).fetchone()
    return json.loads(row["payload"]) if row else None


def get_stamp(asin: str) -> dict | None:
    """The last stamping outcome for one requested ASIN, or None."""
    with db() as conn:
        row = conn.execute(
            "SELECT asin, item_id, outcome, attempts, stamped_at "
            "FROM book_stamps WHERE asin=?", (asin,)).fetchone()
    return dict(row) if row else None


def put_stamp(asin: str, item_id: str, outcome: str) -> None:
    """Record a stamping outcome, counting the attempts at that ASIN."""
    with db() as conn:
        conn.execute(
            "INSERT INTO book_stamps(asin,item_id,outcome,attempts,stamped_at) "
            "VALUES(?,?,?,1,?) ON CONFLICT(asin) DO UPDATE SET "
            "item_id=excluded.item_id, outcome=excluded.outcome, "
            "attempts=book_stamps.attempts+1, stamped_at=excluded.stamped_at",
            (asin, item_id or "", outcome, time.time()))


def fulfilled_book_requests() -> list[dict]:
    """Every book request that has reached the library, one per ASIN.

    Across accounts: two people asking for one book is one book to stamp. The
    title and authors are the requester's own record of it, which is what the
    library item is found by.
    """
    with db() as conn:
        rows = conn.execute(
            "SELECT item_key, title, authors, MIN(fulfilled_at) AS fulfilled_at "
            "FROM requests WHERE medium='book' AND fulfilled_at IS NOT NULL "
            "GROUP BY item_key").fetchall()
    return [dict(row) for row in rows]


def users_awaiting_books() -> list[str]:
    """Accounts with a book asked for that has not yet been seen to arrive."""
    with db() as conn:
        rows = conn.execute(
            "SELECT DISTINCT user_key FROM requests "
            "WHERE medium='book' AND fulfilled_at IS NULL").fetchall()
    return [row["user_key"] for row in rows]


def put_product(asin: str, payload) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO products(asin,payload,fetched_at) VALUES(?,?,?) "
            "ON CONFLICT(asin) DO UPDATE SET payload=excluded.payload, "
            "fetched_at=excluded.fetched_at",
            (asin, json.dumps(payload), time.time()))


def get_sims(asin: str, axis: str):
    """Cached sims for an (ASIN, axis), or None if absent or stale."""
    cutoff = time.time() - config.SIMS_TTL_HOURS * 3600
    with db() as conn:
        row = conn.execute(
            "SELECT payload FROM sims WHERE cache_key=? AND fetched_at>?",
            (_sims_key(asin, axis), cutoff)).fetchone()
    return json.loads(row["payload"]) if row else None


def put_sims(asin: str, axis: str, payload) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO sims(cache_key,payload,fetched_at) VALUES(?,?,?) "
            "ON CONFLICT(cache_key) DO UPDATE SET payload=excluded.payload, "
            "fetched_at=excluded.fetched_at",
            (_sims_key(asin, axis), json.dumps(payload), time.time()))


def get_audible_alias(source_asin: str) -> str | None:
    """A recent resolution, empty string for a known miss, or None when stale."""
    cutoff = time.time() - config.SIMS_TTL_HOURS * 3600
    with db() as conn:
        row = conn.execute(
            "SELECT audible_asin FROM audible_aliases "
            "WHERE source_asin=? AND resolved_at>?",
            (source_asin, cutoff)).fetchone()
    return row["audible_asin"] if row else None


def put_audible_alias(source_asin: str, audible_asin: str) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO audible_aliases(source_asin,audible_asin,resolved_at) "
            "VALUES(?,?,?) ON CONFLICT(source_asin) DO UPDATE SET "
            "audible_asin=excluded.audible_asin,resolved_at=excluded.resolved_at",
            (source_asin, audible_asin, time.time()))


def get_vectors(kind: str) -> dict:
    """Cached sparse TF-IDF vectors, keyed by Jellyfin item id."""
    with db() as conn:
        rows = conn.execute(
            "SELECT item_id, payload FROM doc_vectors WHERE kind=?",
            (kind,)).fetchall()
    return {r["item_id"]: json.loads(r["payload"]) for r in rows}


def put_vectors(kind: str, vectors: dict) -> None:
    now = time.time()
    with db() as conn:
        conn.execute("DELETE FROM doc_vectors WHERE kind=?", (kind,))
        conn.executemany(
            "INSERT INTO doc_vectors(item_id,kind,payload,built_at) "
            "VALUES(?,?,?,?)",
            [(k, kind, json.dumps(v), now) for k, v in vectors.items()])


def dismissed_asins(user_key: str) -> set:
    with db() as conn:
        rows = conn.execute(
            "SELECT asin FROM dismissed WHERE user_key=?", (user_key,)).fetchall()
    return {row["asin"] for row in rows}


def dismiss(user_key: str, asin: str) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO dismissed(user_key,asin,dismissed_at) VALUES(?,?,?) "
            "ON CONFLICT(user_key,asin) DO NOTHING",
            (user_key, asin, time.time()))


def restore(user_key: str, asin: str) -> bool:
    """Undo a dismissal. True when there was one to undo."""
    with db() as conn:
        cur = conn.execute("DELETE FROM dismissed WHERE user_key=? AND asin=?",
                           (user_key, asin))
    return cur.rowcount > 0


# --- what an account has said about suggestions (app/taste.py) ---------------


def taste_mark(user_key: str, medium: str, item_key: str) -> sqlite3.Row | None:
    """One account's mark on one thing, taken back or not, or None."""
    with db() as conn:
        return conn.execute(
            "SELECT * FROM taste_marks WHERE user_key=? AND medium=? AND item_key=?",
            (user_key, medium, item_key)).fetchone()


class StaleMark(Exception):
    """A change that names a revision the mark has moved on from."""


def put_taste_mark(user_key: str, medium: str, item_key: str, surface: str,
                   opinion: str, had: bool, title: str, details: str,
                   if_revision: int | None = None
                   ) -> tuple[sqlite3.Row | None, sqlite3.Row]:
    """Write one mark and answer the row it replaced and the row it is now.

    One write transaction from the first read to the last, so two changes to
    the same mark arriving together cannot both answer the same "before":
    that answer is what Undo puts back.

    `if_revision` makes the write conditional on the mark still being at that
    revision, which is what Undo sends: a mark changed since, on another
    phone, is left as it is and `StaleMark` is raised.

    The revision is one more than the largest anywhere in the table, taken in
    the same statement that writes the row, so two marks can never share one.
    An empty title or details keeps what the row already had: taking a mark
    back sends neither, and the details of a book that is not in the library
    are what let it count as evidence if the mark is put back.
    """
    with db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute(
            "SELECT * FROM taste_marks WHERE user_key=? AND medium=? AND item_key=?",
            (user_key, medium, item_key)).fetchone()
        if if_revision is not None and (
                previous is None or int(previous["revision"]) != if_revision):
            conn.rollback()
            raise StaleMark(item_key)
        conn.execute(
            "INSERT INTO taste_marks(user_key,medium,item_key,surface,opinion,had,"
            "title,details,marked_at,revision) VALUES(?,?,?,?,?,?,?,?,?,"
            "(SELECT COALESCE(MAX(revision),0)+1 FROM taste_marks)) "
            "ON CONFLICT(user_key,medium,item_key) DO UPDATE SET "
            "surface=excluded.surface, opinion=excluded.opinion, had=excluded.had, "
            "title=CASE WHEN excluded.title!='' THEN excluded.title ELSE taste_marks.title END, "
            "details=CASE WHEN excluded.details!='{}' THEN excluded.details "
            "ELSE taste_marks.details END, "
            "marked_at=excluded.marked_at, revision=excluded.revision",
            (user_key, medium, item_key, surface, opinion, 1 if had else 0,
             title, details, time.time()))
        current = conn.execute(
            "SELECT * FROM taste_marks WHERE user_key=? AND medium=? AND item_key=?",
            (user_key, medium, item_key)).fetchone()
    return previous, current


def taste_marks(user_key: str, medium: str) -> list[sqlite3.Row]:
    """Every mark one account has made in one medium, oldest first.

    Marks taken back are included: a mark taken back is the newest thing said
    about its item, and has to override an older mark that reaches the same
    item another way (see `taste.Mark.active`).
    """
    with db() as conn:
        return conn.execute(
            "SELECT * FROM taste_marks WHERE user_key=? AND medium=? "
            "ORDER BY revision",
            (user_key, medium)).fetchall()


def taste_revision(user_key: str, medium: str) -> int:
    """The newest revision among one account's marks in one medium, or 0."""
    with db() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(revision),0) AS revision FROM taste_marks "
            "WHERE user_key=? AND medium=?", (user_key, medium)).fetchone()
    return int(row["revision"])


# --- outside catalogues that are not Audible ---------------------------------
#
# One table for all of them, keyed by a string each caller namespaces itself.
# Separate functions per source would each need the same three lines and the
# same TTL argument, and the shapes stored are already opaque JSON.


def get_external(cache_key: str, ttl_hours: float):
    """A cached answer from an outside catalogue, or None if absent or stale.

    A *recorded miss* is not None. These caches store misses deliberately --
    a book no rating source has heard of is an answer, and re-asking three
    catalogues about it on every shelf build is what the cache exists to stop.
    Callers tell the two apart by what they stored.
    """
    cutoff = time.time() - ttl_hours * 3600
    with db() as conn:
        row = conn.execute(
            "SELECT payload FROM external_facts "
            "WHERE cache_key=? AND fetched_at>?",
            (cache_key, cutoff)).fetchone()
    return json.loads(row["payload"]) if row else None


def drop_external(cache_key: str) -> None:
    """Forget one cached answer outright.

    A real DELETE rather than storing null. `get_external` would read a stored
    null as "nothing cached" and do the right thing, but only by accident --
    the row would still be there, and the next person to read this code would
    have to work out which of the two nothings it meant.
    """
    with db() as conn:
        conn.execute("DELETE FROM external_facts WHERE cache_key=?",
                     (cache_key,))


def put_external(cache_key: str, payload) -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO external_facts(cache_key,payload,fetched_at) "
            "VALUES(?,?,?) ON CONFLICT(cache_key) DO UPDATE SET "
            "payload=excluded.payload, fetched_at=excluded.fetched_at",
            (cache_key, json.dumps(payload), time.time()))


# --- what one account has told this service about itself ---------------------

#: Only these may be written per account. The same allowlist reasoning as
#: `settings.WRITABLE`: a table that can hold arbitrary names is one where a
#: bug writes something load-bearing.
USER_WRITABLE = frozenset({"HARDCOVER_TOKEN", "SERIES_SEASONS", "REQUEST_NOTICES"})

#: Never logged, never rendered back into a form field. The credential; which
#: seasons somebody usually asks for is nobody's secret, and a keyholder page
#: counts them.
USER_SECRET = frozenset({"HARDCOVER_TOKEN"})


def user_setting(user_key: str, name: str) -> str | None:
    """One account's own value for a setting, or None if they have not set it.

    Deliberately NOT falling back to the household's value here. Some callers
    want that fallback and some must not have it -- a personal reading history
    read with somebody else's token is the wrong answer, not a degraded one --
    so the fallback is the caller's decision and is spelled out where it is
    made.
    """
    with db() as conn:
        row = conn.execute(
            "SELECT value FROM user_settings WHERE user_key=? AND name=?",
            (user_key, name)).fetchone()
    return row["value"] if row else None


def put_user_setting(user_key: str, name: str, value: str) -> None:
    """Set or clear one account's value. An empty value deletes the row.

    Deleting rather than storing an empty string, for the reason `account_caps`
    deletes to clear: absent is the only way to say "I have not set this", and
    an empty string is a value somebody could have meant.
    """
    if name not in USER_WRITABLE:
        raise ValueError(f"{name} is not a per-account setting")
    with db() as conn:
        if not value:
            conn.execute(
                "DELETE FROM user_settings WHERE user_key=? AND name=?",
                (user_key, name))
            return
        conn.execute(
            "INSERT INTO user_settings (user_key, name, value, set_at) "
            "VALUES (?,?,?,?) ON CONFLICT (user_key, name) DO UPDATE SET "
            "value=excluded.value, set_at=excluded.set_at",
            (user_key, name, value, time.time()))


def setting_by_account(name: str) -> dict[str, str]:
    """Every account's own value for one setting, keyed by account.

    For settings that are not secret only: this is how a keyholder page shows
    who chose what. Refused for a secret one, which must never leave the table
    in bulk.
    """
    if name in USER_SECRET:
        raise ValueError(f"{name} is secret and is never read in bulk")
    with db() as conn:
        rows = conn.execute(
            "SELECT user_key, value FROM user_settings WHERE name=?",
            (name,)).fetchall()
    return {row["user_key"]: row["value"] for row in rows}


def accounts_with_setting(name: str) -> int:
    """How many accounts have set one thing. For the doctor, never the value."""
    with db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM user_settings WHERE name=?",
            (name,)).fetchone()
    return int(row["n"]) if row else 0


# --------------------------------------------------------------------------
# Imported lists
# --------------------------------------------------------------------------

def put_import(import_id: str, user_key: str, medium: str, state: str,
               total: int, payload, source: bytes | None = None) -> None:
    """Write down a list somebody has just uploaded."""
    now = time.time()
    with db() as conn:
        conn.execute(
            "INSERT INTO imports (import_id, user_key, medium, state, done, "
            "total, payload, created_at, touched_at) VALUES (?,?,?,?,0,?,?,?,?)",
            (import_id, user_key, medium, state, total,
             json.dumps(payload), now, now))
        if source is not None:
            conn.execute("INSERT INTO import_sources(import_id, data) VALUES (?,?)",
                         (import_id, source))


def import_source(import_id: str) -> bytes | None:
    with db() as conn:
        row = conn.execute("SELECT data FROM import_sources WHERE import_id=?",
                           (import_id,)).fetchone()
    return bytes(row["data"]) if row is not None else None


def get_import(import_id: str) -> sqlite3.Row | None:
    with db() as conn:
        return conn.execute("SELECT * FROM imports WHERE import_id=?",
                            (import_id,)).fetchone()


def touch_import(import_id: str, done: int) -> None:
    """Say how many rows of a running import are behind it.

    `touched_at` moves with it, which is what tells a later reader the
    difference between a pass still working and one whose container was
    restarted out from under it.
    """
    with db() as conn:
        conn.execute("UPDATE imports SET done=?, touched_at=? WHERE import_id=?",
                     (done, time.time(), import_id))


def close_import(import_id: str, state: str, payload) -> None:
    """Move an import into its next state, with whatever it worked out."""
    with db() as conn:
        conn.execute(
            "UPDATE imports SET state=?, payload=?, touched_at=? "
            "WHERE import_id=?",
            (state, json.dumps(payload), time.time(), import_id))


def queue_rows(user_key: str, medium: str, import_id: str,
               rows: list[tuple[int, str, dict]]) -> int:
    """Put ticked rows of an imported list in this account's queue.

    `rows` is (line, label, hit) for each, in the order they are to be asked
    for. Returns how many were queued.
    """
    now = time.time()
    with db() as conn:
        conn.executemany(
            "INSERT INTO import_queue (user_key, medium, import_id, line, "
            "label, hit, queued_at) VALUES (?,?,?,?,?,?,?)",
            [(user_key, medium, import_id, line, label, json.dumps(hit), now)
             for line, label, hit in rows])
    return len(rows)


def queued(user_key: str, medium: str | None = None) -> list[sqlite3.Row]:
    """This account's waiting rows, oldest first."""
    with db() as conn:
        if medium is None:
            return conn.execute(
                "SELECT * FROM import_queue WHERE user_key=? ORDER BY id",
                (user_key,)).fetchall()
        return conn.execute(
            "SELECT * FROM import_queue WHERE user_key=? AND medium=? "
            "ORDER BY id", (user_key, medium)).fetchall()


def queued_count(user_key: str, medium: str | None = None) -> int:
    with db() as conn:
        if medium is None:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM import_queue WHERE user_key=?",
                (user_key,)).fetchone()
        else:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM import_queue WHERE user_key=? "
                "AND medium=?", (user_key, medium)).fetchone()
    return int(row["n"])


def queue_owners() -> list[str]:
    """Every account with something waiting in the import queue."""
    with db() as conn:
        return [row["user_key"] for row in conn.execute(
            "SELECT DISTINCT user_key FROM import_queue ORDER BY user_key")]


def is_queued(row_id: int) -> bool:
    """Whether a waiting row is still there, not stopped or already asked for."""
    with db() as conn:
        return conn.execute("SELECT 1 FROM import_queue WHERE id=?",
                            (row_id,)).fetchone() is not None


def unqueue(row_id: int, outcome: str = "", detail: str = "") -> None:
    """Remove a completed queue entry and record its outcome in one transaction."""
    with db() as conn:
        if outcome:
            conn.execute(
                "UPDATE import_rows SET outcome=?,outcome_detail=? "
                "WHERE (import_id,line) IN (SELECT import_id,line FROM import_queue WHERE id=?)",
                (outcome, detail, row_id))
        conn.execute("DELETE FROM import_queue WHERE id=?", (row_id,))


def clear_queue(user_key: str) -> int:
    """Drop everything this account has waiting. Returns how many went."""
    with db() as conn:
        cur = conn.execute("DELETE FROM import_queue WHERE user_key=?",
                           (user_key,))
    return cur.rowcount


def prune_imports(before: float) -> int:
    """Forget imports older than a cutoff. Returns how many went.

    They are somebody's uploaded file and there is no reason to keep one after
    it has been acted on -- but they are deleted on a clock rather than on
    completion, because the report of what was asked for is the most useful
    page in the feature and it should survive being closed and reopened. A
    list still being worked through is kept however old it is.
    """
    with db() as conn:
        cur = conn.execute(
            "DELETE FROM imports WHERE created_at < ? AND state <> 'reading'",
            (before,))
        conn.execute("DELETE FROM import_rows WHERE import_id NOT IN "
                     "(SELECT import_id FROM imports)")
        conn.execute("DELETE FROM import_sources WHERE import_id NOT IN "
                     "(SELECT import_id FROM imports)")
    return cur.rowcount


#: The fields of a row that live in their own columns rather than in `data`.
_ROW_COLUMNS = ("line", "state", "outcome", "outcomeDetail")


def put_import_row(import_id: str, row: dict, outcome: str = "",
                   detail: str = "") -> None:
    """Write down one looked-up row of a list, and what became of it."""
    data = {key: value for key, value in row.items() if key not in _ROW_COLUMNS}
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO import_rows (import_id, line, state, data, "
            "outcome, outcome_detail) VALUES (?,?,?,?,?,?)",
            (import_id, row["line"], row["state"], json.dumps(data), outcome,
             detail))


def import_rows(import_id: str) -> list[dict]:
    """A list's looked-up rows, in file order."""
    with db() as conn:
        found = conn.execute(
            "SELECT line, state, data, outcome, outcome_detail FROM import_rows "
            "WHERE import_id=? ORDER BY line", (import_id,)).fetchall()
    return [{**json.loads(row["data"]), "line": row["line"],
             "state": row["state"], "outcome": row["outcome"],
             "outcomeDetail": row["outcome_detail"]} for row in found]


def import_row_lines(import_id: str) -> set[int]:
    """Which lines of a list have been looked up so far."""
    with db() as conn:
        return {row["line"] for row in conn.execute(
            "SELECT line FROM import_rows WHERE import_id=?", (import_id,))}


def set_import_outcome(import_id: str, line: int, outcome: str,
                       detail: str = "") -> None:
    with db() as conn:
        conn.execute(
            "UPDATE import_rows SET outcome=?, outcome_detail=? "
            "WHERE import_id=? AND line=?", (outcome, detail, import_id, line))


def import_hits(user_key: str, medium: str, outcomes: tuple[str, ...]) -> list[dict]:
    """The hits this account's lists have queued, or asked for with one of `outcomes`."""
    marks = ",".join("?" * len(outcomes))
    with db() as conn:
        queued = conn.execute(
            "SELECT hit FROM import_queue WHERE user_key=? AND medium=?",
            (user_key, medium)).fetchall()
        rows = conn.execute(
            "SELECT r.data FROM import_rows r JOIN imports i ON i.import_id = r.import_id "
            f"WHERE i.user_key=? AND i.medium=? AND r.outcome IN ({marks})",
            (user_key, medium, *outcomes)).fetchall()
    out = [json.loads(row["hit"]) for row in queued]
    for row in rows:
        hit = json.loads(row["data"]).get("hit")
        if isinstance(hit, dict):
            out.append(hit)
    return out


def leave_undecided(import_id: str) -> int:
    """Mark every row nobody has decided about yet as left. Returns how many."""
    with db() as conn:
        cur = conn.execute(
            "UPDATE import_rows SET outcome='left' WHERE import_id=? "
            "AND outcome='' AND state IN ('matched', 'uncertain')",
            (import_id,))
    return cur.rowcount


def release_unsent() -> int:
    """Offer again the rows a stopped process had claimed for asking."""
    with db() as conn:
        cur = conn.execute(
            "UPDATE import_rows SET outcome='' WHERE outcome='sending'")
    return cur.rowcount


def drop_legacy_imports() -> int:
    """Forget lists kept the old way, with their rows inside the batch.

    They come from the importer that asked for nothing until somebody
    confirmed, and read as this one does they would say exact matches were
    near misses. They are at most a couple of days old by the retention rule.
    """
    with db() as conn:
        legacy = [row["import_id"] for row in conn.execute(
            "SELECT import_id, payload FROM imports")
            if json.loads(row["payload"]).get("rows")]
        conn.executemany("DELETE FROM imports WHERE import_id=?",
                         [(import_id,) for import_id in legacy])
    return len(legacy)


def import_playlist(user_key: str, name_key: str) -> sqlite3.Row | None:
    with db() as conn:
        return conn.execute(
            "SELECT * FROM import_playlists WHERE user_key=? AND name_key=?",
            (user_key, name_key)).fetchone()


def put_import_playlist(user_key: str, name_key: str, name: str,
                        playlist_id: str) -> None:
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO import_playlists (user_key, name_key, name, "
            "playlist_id, created_at) VALUES (?,?,?,?,?)",
            (user_key, name_key, name, playlist_id, time.time()))


def drop_import_playlist(user_key: str, name_key: str) -> None:
    with db() as conn:
        conn.execute("DELETE FROM import_playlists WHERE user_key=? AND name_key=?",
                     (user_key, name_key))


def add_playlist_lines(playlist_id: str, import_id: str,
                       lines: list[tuple[int, str]]) -> None:
    """Write down which line each song put in a playlist came from."""
    with db() as conn:
        conn.executemany(
            "INSERT OR REPLACE INTO playlist_lines (playlist_id, import_id, line, "
            "item_id) VALUES (?,?,?,?)",
            [(playlist_id, import_id, line, item) for line, item in lines])


def playlist_lines(playlist_id: str, import_id: str) -> dict[int, str]:
    with db() as conn:
        return {row["line"]: row["item_id"] for row in conn.execute(
            "SELECT line, item_id FROM playlist_lines WHERE playlist_id=? "
            "AND import_id=?", (playlist_id, import_id))}


def playlist_line_count(import_id: str, playlist_id: str = "") -> int:
    """Lines of a list in its playlists, or in one of them."""
    with db() as conn:
        return int(conn.execute(
            "SELECT COUNT(*) AS n FROM playlist_lines WHERE import_id=? "
            "AND (?='' OR playlist_id=?)",
            (import_id, playlist_id, playlist_id)).fetchone()["n"])


def add_pending(user_key: str, playlist_id: str, import_id: str, line: int,
                title: str, artist: str, album: str = "",
                item_id: str = "") -> None:
    with db() as conn:
        conn.execute(
            "INSERT INTO playlist_pending (user_key, playlist_id, import_id, line, "
            "title, artist, album, item_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (user_key, playlist_id, import_id, line, title, artist, album,
             item_id, time.time()))


def pending_all() -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute(
            "SELECT * FROM playlist_pending ORDER BY playlist_id, import_id, line"
        ).fetchall()


def pending_count(import_id: str, playlist_id: str = "") -> int:
    """A list's songs still to go into its playlists, or into one of them."""
    with db() as conn:
        return int(conn.execute(
            "SELECT COUNT(*) AS n FROM playlist_pending WHERE import_id=? "
            "AND (?='' OR playlist_id=?)",
            (import_id, playlist_id, playlist_id)).fetchone()["n"])


def drop_pending(pending_id: int) -> None:
    with db() as conn:
        conn.execute("DELETE FROM playlist_pending WHERE id=?", (pending_id,))


def drop_pending_for(playlist_id: str) -> int:
    with db() as conn:
        return conn.execute("DELETE FROM playlist_pending WHERE playlist_id=?",
                            (playlist_id,)).rowcount


def prune_pending(before: float) -> int:
    with db() as conn:
        return conn.execute("DELETE FROM playlist_pending WHERE created_at < ?",
                            (before,)).rowcount


def imports_in_state(state: str) -> list[sqlite3.Row]:
    with db() as conn:
        return conn.execute("SELECT * FROM imports WHERE state=?",
                            (state,)).fetchall()


def imports_for(user_key: str, limit: int = 10) -> list[sqlite3.Row]:
    """This account's most recent lists, newest first."""
    with db() as conn:
        return conn.execute(
            "SELECT * FROM imports WHERE user_key=? ORDER BY created_at DESC "
            "LIMIT ?", (user_key, limit)).fetchall()
