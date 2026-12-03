"""Building and caching one user's shelves.

Separated from the request handlers because two surfaces read shelves -- the
HTML pages and the JSON API -- and they must share one cache, one lock per
user, and one answer to who owes the playlist a write.
"""
import time
from threading import Lock, Thread

from .. import jellyfin, logs
from .. import taste as marking
from . import engine, store

log = logs.get("shelves")

# Recomputing needs Jellyfin plus (on a cold SQLite cache) Audible. Each user has
# an independent entry and lock: one slow first load must not leak or overwrite
# another user's result, and simultaneous loads for one user should compute once.
_cache_locks: dict[str, Lock] = {}
_cache_guard = Lock()
CACHE_TTL_SECONDS = 3600


# Each entry is (computed_at, data, playlist_written). The flag exists because
# the JSON API reads shelves without writing a playlist: without it, one API
# read would seed a cache entry that every later web request then served, and
# the playlist would quietly stop being updated at all.
_cache: dict[str, tuple[float, dict, bool]] = {}


# Search must not pay for a shelf. A cold shelf build is 14.6 seconds over this
# library and calls Audible; this is one Jellyfin listing, and it answers the
# only question search asks of the library -- "do we already have this".
OWNED_TTL_SECONDS = 900
_owned_cache: dict[str, tuple[float, tuple[set, dict]]] = {}

# The same listing's books under each series name, published with the index so
# the two are always one listing's worth. What a series search plans against.
_series_cache: dict[str, dict[str, list[dict]]] = {}


def owned_index(user: jellyfin.User) -> tuple[set, dict]:
    """ASINs owned, and normalised-title -> author-set, for one account.

    Cached separately from the shelves, and briefly: a book bought since the
    last search should stop being offered without waiting an hour for the
    shelf's own entry to age out.

    An expired index is served while a rebuild runs behind it. Blocking at the
    boundary buys nothing: the answer served a second before it expired was
    already `OWNED_TTL_SECONDS` old and nobody waited for that one, so waiting
    here trades a knowably-stale answer for a page that reads as broken. The
    home page asks for this, to settle book arrivals -- measured on the live
    server at 14.4 s with the index expired against 0.5 s with it in hand.
    """
    with _cache_guard:
        entry = _owned_cache.get(user.key)
    if entry:
        if time.monotonic() - entry[0] > OWNED_TTL_SECONDS:
            _rebuild_owned_behind(user)
        return entry[1]
    return _list_and_publish(user)[0]


def series_index(user: jellyfin.User) -> tuple[tuple[set, dict], dict[str, list[dict]]]:
    """`owned_index`, and the library's books under each series name beside it,
    both from one listing.

    What a series search plans against, served the way the index is: from
    memory, an expired pair while a rebuild runs behind it. Listing the library
    was eleven of the twelve and a half seconds a search for "disney" took, of
    the twenty the client gives a search (2026-09-24). Asking for a series
    still lists it afresh: see `series.want_series`.
    """
    with _cache_guard:
        entry = _owned_cache.get(user.key)
        by_series = _series_cache.get(user.key)
    if entry and by_series is not None:
        if time.monotonic() - entry[0] > OWNED_TTL_SECONDS:
            _rebuild_owned_behind(user)
        return entry[1], by_series
    return _list_and_publish(user)


def _list_and_publish(user: jellyfin.User) -> tuple[tuple[set, dict], dict[str, list[dict]]]:
    """List one account's library, and publish what the caches keep of it."""
    library = jellyfin.books(user.id)
    index = engine._owned_index(library)
    # Read by a book search, which folds a book's versions into one row.
    # Imported here: versions reads series, which imports this module.
    from . import versions
    index[1].held = versions.Held(library)
    by_series = engine._books_by_series(library)
    _publish_owned(user.key, index, by_series)
    return index, by_series


def refresh_owned(user: jellyfin.User) -> tuple[set, dict]:
    """List one account's library now and publish its index.

    For a caller told that something new is in the library (`notices`), to
    whom the cached index -- up to `OWNED_TTL_SECONDS` old, and served stale
    while it rebuilds -- would say the new book is not there yet.
    """
    return _list_and_publish(user)[0]


#: Being rebuilt, so a stale answer served to one reader is not rebuilt again
#: by the next four.
_refreshing_owned: set[str] = set()


def _rebuild_owned_behind(user: jellyfin.User) -> None:
    """Rebuild one account's library index where nobody is waiting for it."""
    with _cache_guard:
        if user.key in _refreshing_owned:
            return
        _refreshing_owned.add(user.key)

    def run() -> None:
        try:
            _list_and_publish(user)
        except Exception as exc:  # noqa: BLE001 - a rebuild with no caller
            # must never take the process down, and the previous index is
            # still being served. `_publish_owned` is not reached, so the
            # entry keeps its old timestamp and the next reader tries again.
            log.warning("background library index refresh failed user=%s: %s",
                        user.key, exc)
        finally:
            with _cache_guard:
                _refreshing_owned.discard(user.key)

    Thread(target=run, name=f"owned-index-{user.key}", daemon=True).start()


def _publish_owned(user_key: str, index: tuple[set, dict],
                   by_series: dict[str, list[dict]] | None) -> None:
    """Make an index somebody has just built available to the next reader.

    A shelf build lists the library and derives this on the way past. Without
    this the next caller to want it -- a search, or the arrival check on this
    account's requests -- lists all 3,352 books again to derive the same thing,
    in front of whoever opened the screen.

    The books by series go in under the same lock, so `series_index` never
    pairs one listing's index with another's series. An index that comes
    without them clears the old ones, and the next series search lists afresh.
    """
    with _cache_guard:
        _owned_cache[user_key] = (time.monotonic(), index)
        if by_series is None:
            _series_cache.pop(user_key, None)
        else:
            _series_cache[user_key] = by_series


def _lock_for(user_key: str) -> Lock:
    with _cache_guard:
        return _cache_locks.setdefault(user_key, Lock())


def _fresh_entry(user_key: str) -> tuple[dict, bool] | None:
    with _cache_guard:
        entry = _cache.get(user_key)
    if entry and time.monotonic() - entry[0] <= CACHE_TTL_SECONDS:
        return entry[1], entry[2]
    return None


# In flight, so a slow rebuild started by one request is not started again by
# the four that arrive while it runs.
_refreshing: set[str] = set()


def _stale_entry(user_key: str) -> dict | None:
    """The last shelf for this account however old, memory first then disk."""
    with _cache_guard:
        entry = _cache.get(user_key)
    if entry:
        return entry[1]
    try:
        stored = store.get_shelf(user_key)
    except Exception as exc:  # noqa: BLE001 - a cache that cannot be read is a
        # cache miss, not a failed request. Computing is slow, never wrong.
        log.warning("could not read the persisted shelf user=%s: %s", user_key, exc)
        return None
    if stored is None:
        return None
    data, computed_at = stored
    with _cache_guard:
        # Seeded as already stale: `time.monotonic()` and a wall clock cannot be
        # compared, so an age measured across a restart is not knowable. Treating
        # it as due for a refresh is the honest reading, and the refresh happens
        # behind the answer rather than in front of it.
        _cache[user_key] = (float("-inf"), data, False)
    log.info("shelves restored from disk user=%s age=%.0fs",
             user_key, max(0.0, time.time() - computed_at))
    return data


def _entry_computed_since(user_key: str, moment: float,
                          revision: int = 0) -> tuple[dict, bool] | None:
    """A shelf that finished rebuilding while this caller waited for the lock.

    A forced rebuild costs twelve seconds, so three of them in fifteen seconds
    are not three answers -- they are one answer and two rebuilds nobody is
    waiting for. A caller that arrived before a rebuild started could not have
    asked for anything fresher than what that rebuild produced, so it is served
    the same shelf rather than queueing another one behind it.

    Unless that rebuild read older marks than this caller knows of. Finishing
    after the caller arrived says nothing about when it read them: a build that
    began before a mark and ended after it would otherwise be handed to the
    very rebuild the mark asked for.
    """
    with _cache_guard:
        entry = _cache.get(user_key)
    if entry and entry[0] >= moment and _built_from(entry[1]) >= revision:
        return entry[1], entry[2]
    return None


def _built_from(data: dict) -> int:
    """The mark revision a shelf was built from; 0 for one from before marks."""
    try:
        return int(data.get("marks_revision") or 0)
    except (TypeError, ValueError):
        return 0


def _refresh_behind(user: jellyfin.User, update_playlist: bool) -> None:
    """Recompute out of band, so the stale answer served just now goes stale less."""
    with _cache_guard:
        if user.key in _refreshing:
            return
        _refreshing.add(user.key)

    def run() -> None:
        try:
            result(user, force=True, update_playlist=update_playlist)
        except Exception as exc:  # noqa: BLE001 - a background refresh must never
            # take the process down, and the stale answer is still being served.
            log.warning("background shelf refresh failed user=%s: %s", user.key, exc)
        finally:
            with _cache_guard:
                _refreshing.discard(user.key)

    Thread(target=run, name=f"shelf-refresh-{user.key}", daemon=True).start()


def result(user: jellyfin.User, force: bool = False,
            update_playlist: bool = True) -> dict:
    """The cached shelves, with arrivals removed from the unowned suggestions.

    Ownership has a shorter lifetime than recommendations. A search or arrival
    sweep may already know about a book added elsewhere while the hour-old
    recommendation snapshot still offers it. Filter every cache path against
    that newer listing without waiting for another recommendation build.
    """
    data = engine.present(
        user.key, _result(user, force=force, update_playlist=update_playlist))
    if not data.get("discover"):
        return data
    with _cache_guard:
        entry = _owned_cache.get(user.key)
        rebuilding_shelf = user.key in _refreshing
    # Restoring a shelf after a restart already starts a full rebuild, which
    # publishes ownership on completion. Do not pay for a second listing here.
    if entry is None:
        return data
    if (not rebuilding_shelf
            and time.monotonic() - entry[0] > OWNED_TTL_SECONDS):
        _rebuild_owned_behind(user)
    return unowned_suggestions(data, entry[1])


def unowned_suggestions(data: dict, owned: tuple[set, dict]) -> dict:
    """A snapshot with only unowned suggestions, preserving its other fields.

    Return a view rather than rewriting the persisted recommendation snapshot:
    an item removed from the library can be suggested again, and other readers
    keep their own snapshot and recommendation attribution.
    """
    discover = data.get("discover") or []
    kept = [row for row in discover if not engine._already_owned(row, *owned)]
    return {**data, "discover": kept} if len(kept) != len(discover) else data


def _result(user: jellyfin.User, force: bool = False,
            update_playlist: bool = True) -> dict:
    """This user's shelves, computing them only when the cache cannot answer.

    `update_playlist=False` is the API's read: it must not have side effects on
    a GET. A cached entry computed that way still owes the playlist its write,
    so a later web request pays it from the cached ids rather than recomputing.

    A stale entry is served immediately and refreshed behind the answer. The
    rebuild costs twelve seconds -- nine of them one Jellyfin listing of 3,352
    books, which is that slow because it asks for `People` and cannot stop:
    414 books here carry an Author person and no AlbumArtist. Waiting for that
    in front of the screen is the thing being fixed; an hour-old shelf is not
    worth a twelve-second wait, and this one only ever happens once per account.
    """
    requested_at = time.monotonic()
    revision = marking.revision(user.key, store.MEDIUM)
    if not force and (cached := _fresh_entry(user.key)) is not None:
        data, written = cached
        log.debug("shelves cache hit user=%s playlist_written=%s", user.key, written)
        # Young, but older than a mark made since: served (the caller filters
        # it against the marks) while a rebuild that reads them runs behind.
        if _built_from(data) < revision:
            rebuild_after_mark(user)
        if update_playlist and not written:
            write_playlist(user, data)
        return data
    if not force and (stale := _stale_entry(user.key)) is not None:
        log.info("shelves serving a stale answer while it rebuilds user=%s", user.key)
        _refresh_behind(user, update_playlist)
        if update_playlist:
            write_playlist(user, stale)
        return stale
    with _lock_for(user.key):
        if not force and (cached := _fresh_entry(user.key)) is not None:
            data, written = cached
            if update_playlist and not written:
                write_playlist(user, data)
            return data
        if force and (recent := _entry_computed_since(
                user.key, requested_at, revision)) is not None:
            data, written = recent
            log.info("shelves rebuilt while this request waited user=%s", user.key)
            if update_playlist and not written:
                write_playlist(user, data)
            return data
        log.info("shelves computing user=%s force=%s update_playlist=%s",
                 user.key, force, update_playlist)
        started = time.monotonic()
        # The playlist is written below, once this shelf is the cached one,
        # never from inside the build: a write of an older shelf that is
        # still on its way then finds it here and writes nothing, where
        # before it could land between this build's write and its caching.
        data = engine.run(user, update_playlist=False)
        # Popped before the shelf is cached or persisted: they are larger than
        # the shelf itself, and the index's sets do not survive a JSON round
        # trip.
        _publish_owned(user.key, data.pop("owned_index"),
                       data.pop("books_by_series", None))
        data.pop("playlist_owed", None)
        with _cache_guard:
            _cache[user.key] = (time.monotonic(), data, False)
        # Written after the memory cache, so a failure to persist costs the next
        # restart and nothing else.
        try:
            store.put_shelf(user.key, data)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not persist shelf user=%s: %s", user.key, exc)
        log.info("shelves computed user=%s own=%d unowned=%d in %.1fs",
                 user.key, len(data.get("own") or []),
                 len(data.get("discover") or []), time.monotonic() - started)
        if update_playlist:
            write_playlist(user, data)
        return data


def write_playlist(user: jellyfin.User, data: dict) -> None:
    """Settle a cached result's outstanding playlist write, without recomputing.

    Best-effort. This is upkeep on a second, optional way of reading the shelf,
    and it now runs on the request that serves the shelf itself -- so an
    account Jellyfin will not let create a playlist must lose the playlist,
    not the shelf.

    The name comes from the configuration rather than from `data`, which is a
    snapshot: a shelf persisted before PLAYLIST_OWNER was set carries the name
    that setting exists to correct, and writing it would create the orphan
    playlist -- from disk, on the first request after a restart, before the
    rebuild that would have got it right.
    """
    name = engine._playlist_name(user)
    log.info("settling deferred playlist write user=%s name=%r items=%d",
             user.key, name, len(data.get("own") or []))

    def still_current() -> bool:
        # Only the newest shelf is published. One cached since this read
        # began owes the playlist its own write, and an older one writing
        # after it would put back what it replaced.
        with _cache_guard:
            entry = _cache.get(user.key)
        return entry is not None and entry[1] is data

    try:
        # Against the marks as they stand now, one writer at a time: see
        # `engine.publish_playlist`.
        _, settled = engine.publish_playlist(user, data.get("own") or [], still_current)
    except Exception as exc:  # noqa: BLE001 - see the docstring
        log.warning("could not write the playlist user=%s: %s", user.key, exc)
        return
    if not settled:
        return
    with _cache_guard:
        entry = _cache.get(user.key)
        if entry is not None and entry[1] is data:
            _cache[user.key] = (entry[0], entry[1], True)


def invalidate(user_key: str | None = None) -> None:
    """Forget a shelf in memory AND on disk.

    Both, or the stale-answer path would read back from disk the very thing
    that was just invalidated: a dismissed book would reappear on the next
    load and stay until a background rebuild happened to finish.
    """
    with _cache_guard:
        if user_key is None:
            _cache.clear()
        else:
            _cache.pop(user_key, None)
    try:
        store.forget_shelf(user_key)
    except Exception as exc:  # noqa: BLE001 - the memory cache is already clear
        log.warning("could not forget the persisted shelf user=%s: %s", user_key, exc)


def expire(user_key: str) -> None:
    """Mark a shelf due for a rebuild without throwing it away.

    `invalidate` drops the persisted copy too, which leaves `_stale_entry` with
    nothing to answer from -- so the next page load pays for the whole 12 to 22
    second rebuild in front of whoever asked. That is exactly what the refresh
    button says it avoids, and it was also the cost of every dismissal.

    Dropping only the memory entry leaves the persisted shelf to be served
    immediately while the rebuild runs behind it, which is the path `result`
    already has for a shelf that has merely gone stale.
    """
    with _cache_guard:
        _cache.pop(user_key, None)
    log.info("shelf expired user=%s; the next read serves the stored one and "
             "rebuilds behind it", user_key)


def forget_asin(asin: str, user_key: str | None = None) -> None:
    """Drop one book from cached unowned shelves.

    Household-wide by default, because Listenarr is shared and a book one
    person requests should stop being offered to everybody. `user_key` narrows
    it to one account, which is what a dismissal is: hiding a suggestion is a
    statement about one person's taste and must not withdraw the book from the
    other nine.

    This used to clear the whole cache, which was cheap when requests arrived
    from one browser and is not now that ten accounts can make one from a
    phone: every request would push every user through a cold Jellyfin and
    Audible recompute. Removing the row costs nothing and has the same visible
    effect.
    """
    dropped = []
    with _cache_guard:
        for key, (at, data, written) in list(_cache.items()):
            if user_key is not None and key != user_key:
                continue
            discover = data.get("discover") or []
            kept = [row for row in discover if row.get("asin") != asin]
            if len(kept) != len(discover):
                _cache[key] = (at, {**data, "discover": kept}, written)
                dropped.append(key)
    # And on disk, for the same reason: a restart in between would otherwise
    # offer the book again to everyone it was just withdrawn from.
    for key in dropped:
        with _cache_guard:
            entry = _cache.get(key)
        if entry:
            try:
                store.put_shelf(key, entry[1])
            except Exception as exc:  # noqa: BLE001
                log.warning("could not persist the trimmed shelf user=%s: %s", key, exc)
    log.info("asin=%s removed from %d cached shelves %s", asin, len(dropped), dropped)


#: Rebuilds a mark asked for, one at a time per account. See
#: `taste.BehindRebuilds`.
_after_marks = marking.BehindRebuilds("book-shelf")


def rebuild_after_mark(user: jellyfin.User) -> None:
    """Rebuild this account's shelves behind the answer, once a mark has outdated them.

    Without writing the playlist: the build finishing may already be older than
    a mark made while it ran. The deferred write the next ordinary read settles
    is checked against the marks as they stand then.
    """
    def rebuild() -> None:
        with _cache_guard:
            entry = _cache.get(user.key)
        # A pull to refresh may have rebuilt it from these marks already.
        if entry is not None and _built_from(entry[1]) >= marking.revision(
                user.key, store.MEDIUM):
            return
        result(user, force=True, update_playlist=False)

    _after_marks.request(user.key, rebuild)


def _cached_rows(user_key: str, shelf: str) -> list[dict]:
    """One shelf's rows as last built for this account, memory first then disk."""
    with _cache_guard:
        entry = _cache.get(user_key)
    if entry is not None:
        return list(entry[1].get(shelf) or [])
    try:
        stored = store.get_shelf(user_key)
    except Exception:  # noqa: BLE001 - nothing cached is an empty answer here
        return []
    return list(stored[0].get(shelf) or []) if stored else []


#: Longest blurb kept with a mark. The text model needs the words, not a
#: publisher's whole page.
MAX_MARKED_DESCRIPTION = 4000


def suggestion_details(user: jellyfin.User, asin: str) -> dict:
    """What one suggested book said about itself, from this account's own shelf.

    Kept with a mark so a book the library does not hold can still count for
    its authors, narrators, blurb and place in a series. Nothing is asked of
    Audible: the row is the one the person was looking at.
    """
    wanted = asin.strip().upper()
    for row in _cached_rows(user.key, "discover"):
        if (row.get("asin") or "").strip().upper() == wanted:
            return {
                "title": row.get("title") or "",
                "authors": list(row.get("authors") or []),
                "narrators": list(row.get("narrators") or []),
                "series": row.get("series") or "",
                "series_position": row.get("series_position"),
                "description": (row.get("description") or "")[:MAX_MARKED_DESCRIPTION],
                # Enough to show the row again should no build bring it back.
                "runtime_min": row.get("runtime_min"),
                "image": row.get("image"),
            }
    return {}


def owned_details(user: jellyfin.User, item_id: str) -> dict:
    """A library book's title, authors and ASIN, for finding its other editions.

    From this account's own shelf where the book is on it, and otherwise from
    Jellyfin. With neither, nothing: the mark then matches by id alone, which
    is safer than a title that might be somebody else's book.
    """
    wanted = jellyfin.normalise_id(item_id)
    for row in _cached_rows(user.key, "own"):
        if jellyfin.normalise_id(row.get("id") or "") == wanted and row.get("authors"):
            return {"title": row.get("title") or "",
                    "authors": list(row.get("authors") or []),
                    "asin": row.get("asin") or ""}
    try:
        item = jellyfin.item_with_path(item_id, user.id)
    except jellyfin.JellyfinUnavailable:
        return {}
    if not item:
        return {}
    return {"title": item.get("Name") or "",
            "authors": engine._authors(item),
            "asin": engine._asin(item) or ""}


def owned_details_many(user: jellyfin.User, item_ids: list[str]) -> dict[str, dict]:
    """`owned_details` for several library books at once, keyed by the id each came as.

    One Jellyfin read for every book this account's own shelf does not
    already describe, rather than one each: a series answered whole from the
    library can be forty books. A book neither knows gets no entry, and its
    mark then matches by id alone, as one made singly would.
    """
    wanted = {jellyfin.normalise_id(item_id): item_id for item_id in item_ids}
    found: dict[str, dict] = {}
    for row in _cached_rows(user.key, "own"):
        given = wanted.get(jellyfin.normalise_id(row.get("id") or ""))
        if given is not None and given not in found and row.get("authors"):
            found[given] = {"title": row.get("title") or "",
                            "authors": list(row.get("authors") or []),
                            "asin": row.get("asin") or ""}
    missing = [given for given in wanted.values() if given not in found]
    if not missing:
        return found
    try:
        items = jellyfin.items_by_id(missing, user.id, "People,ProviderIds")
    except jellyfin.JellyfinUnavailable:
        return found
    for item in items:
        given = wanted.get(jellyfin.normalise_id(item.get("Id") or ""))
        if given is not None and given not in found:
            found[given] = {"title": item.get("Name") or "",
                            "authors": engine._authors(item),
                            "asin": engine._asin(item) or ""}
    return found


def playlist_owed(user: jellyfin.User) -> None:
    """Have the next read publish this account's playlist again.

    After a mark: the playlist was last written from a shelf the mark has
    just outdated, and the rebuild it asked for writes nothing itself.
    """
    with _cache_guard:
        entry = _cache.get(user.key)
        if entry is not None:
            _cache[user.key] = (entry[0], entry[1], False)
