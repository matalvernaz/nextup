"""Where a waiting film or series is, from Radarr's and Sonarr's own queues.

A request list knew only how long somebody had been waiting. This reads what
each tool is doing about it -- downloading, stuck, being added, refused,
failed, or nothing usable found yet -- in the words `phases` keeps, for the
list (`enrich`) and for the trouble notices (`assess_now`).

Like the books' explanations (`books.acquisition`) it never holds a list read
up: each tool's snapshot is kept for a minute and refreshed behind whoever
asked, and a tool that is down or slow costs the list its detail, never its
answer. A snapshot is two reads, the tool's queue and its whole library, so a
request is matched on the film's or series' own id whether or not this
service is what added it to the tool. Both answer in under a second for a
library of a hundred or so series.

Never backend text: a queue entry's error message, path and release name stay
here, and only the fixed sentences below leave.
"""
import json
import threading
import time
from datetime import date, datetime, timezone
from typing import NamedTuple

import httpx

from . import arr, blocked_imports, episode_totals, logs, phases, radarr, sonarr

log = logs.get("queue_details")

_CACHE_SECONDS = 60
_FAILURE_SECONDS = 15
_BUDGET_SECONDS = 5
_MAX_BYTES = 16 * 1024 * 1024
_TIMEOUT = httpx.Timeout(2, connect=1)

#: The request states that are still waiting, and so worth explaining.
_WAITING = ("on_its_way", "still_looking")

#: Worst first. Where one request has several downloads, its row and its
#: notice speak of the worst.
_WORST_FIRST = (phases.IMPORT_BLOCKED, phases.FAILED, phases.STALLED,
                phases.IMPORTING, phases.DOWNLOADING)

# One snapshot per medium, each (tool address, when it goes stale, item key to
# assessment). Network work never holds the lock.
_cache: dict[str, tuple[str, float, dict[str, phases.Assessment]]] = {}
_guard = threading.Lock()
_refreshing: dict[str, threading.Thread] = {}


def _backend(medium: str) -> arr.Arr | None:
    if medium == radarr.MEDIUM:
        return radarr.backend()
    if medium == sonarr.MEDIUM:
        return sonarr.backend()
    return None


def enrich(rows: list[dict]) -> list[dict]:
    """Add each tool's word on the films and series still waiting, where it has one.

    From the snapshot in hand only. A cold or stale one starts a refresh
    behind this read, and the rows go out as they are. Where nothing usable
    has been found yet, it says too when the next search is (`research`).
    """
    asked = {row["medium"] for row in rows
             if row.get("state") in _WAITING and row.get("itemKey")
             and _backend(row.get("medium", "")) is not None}
    snapshots = {medium: _current(medium) for medium in asked}
    found_for = []
    for row in rows:
        found = None
        if row.get("state") in _WAITING:
            found = snapshots.get(row.get("medium"), {}).get(row.get("itemKey"))
        found_for.append(found)
    searches = _next_searches([
        row for row, found in zip(rows, found_for)
        if found is not None and found.phase == phases.NOTHING_FOUND])
    out = []
    for row, found in zip(rows, found_for):
        sentence = found.sentence if found is not None else ""
        when = searches.get((row.get("medium"), row.get("itemKey")))
        if when:
            sentence = f"{sentence} {when}" if sentence else when
        out.append({**row, "detail": sentence} if sentence else row)
    return out


def _next_searches(rows: list[dict]) -> dict[tuple[str, str], str]:
    """When each of these rows' films and series is next searched for, in words."""
    if not rows:
        return {}
    # Imported here: `research` reads this module's snapshots for its pass.
    from . import research
    now = time.time()
    return {key: research.next_search(due, now)
            for key, due in research.schedule(rows).items()}


def _current(medium: str) -> dict[str, phases.Assessment]:
    tool = _backend(medium)
    if tool is None or not tool.configured:
        return {}
    warm(medium)
    with _guard:
        entry = _cache.get(medium)
        return entry[2] if entry and entry[0] == tool.url else {}


def warm(medium: str) -> threading.Thread | None:
    """Start at most one refresh for this medium; callers never wait for it."""
    tool = _backend(medium)
    if tool is None or not tool.configured:
        return None
    with _guard:
        if medium in _refreshing:
            return _refreshing[medium]
        entry = _cache.get(medium)
        if entry and entry[0] == tool.url and time.monotonic() < entry[1]:
            return None
        worker = threading.Thread(target=_refresh, args=(medium, tool),
                                  name=f"queue-details-{medium}", daemon=True)
        _refreshing[medium] = worker
        worker.start()
        return worker


def assess_now(medium: str) -> dict[str, phases.Assessment] | None:
    """Each film's or series' phase by request key, read now; None when the tool cannot say.

    For the trouble notices, which run on a thread of their own. What it reads
    refreshes the list's snapshot on the way past.
    """
    tool = _backend(medium)
    if tool is None or not tool.configured:
        return None
    try:
        snapshot = _snapshot(medium, tool)
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        log.warning("%s queue phases unavailable (%s)", tool.name, type(exc).__name__)
        return None
    with _guard:
        _cache[medium] = (tool.url, time.monotonic() + _CACHE_SECONDS, snapshot)
    return snapshot


def _client(tool: arr.Arr) -> httpx.Client:
    return tool.client(timeout=_TIMEOUT)


def _read(client: httpx.Client, path: str, deadline: float):
    # The guarded read `books.acquisition` uses: one deadline across both reads,
    # checked between chunks so a trickling answer cannot hold the worker, and
    # a cap on the size before anything is parsed.
    body = bytearray()
    with client.stream("GET", path, headers={"Accept-Encoding": "identity"}) as response:
        response.raise_for_status()
        for chunk in response.iter_raw():
            if time.monotonic() >= deadline or len(body) + len(chunk) > _MAX_BYTES:
                raise ValueError("queue snapshot exceeded its read budget")
            body.extend(chunk)
    if time.monotonic() >= deadline:
        raise ValueError("queue snapshot exceeded its read budget")
    return json.loads(body)


def _refresh(medium: str, tool: arr.Arr) -> None:
    snapshot = {}
    lifetime = _FAILURE_SECONDS
    try:
        snapshot = _snapshot(medium, tool)
        lifetime = _CACHE_SECONDS
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        log.warning("%s queue details unavailable (%s); request states are unchanged",
                    tool.name, type(exc).__name__)
    finally:
        with _guard:
            _cache[medium] = (tool.url, time.monotonic() + lifetime, snapshot)
            _refreshing.pop(medium, None)


class _Entry(NamedTuple):
    """One queue entry, reduced to what a phase needs."""

    #: The tool's own id for the film or series.
    owner: object
    #: What is being fetched: the episode, or the entry itself for a film.
    part: object
    #: A phase decided by the entry alone, or "" for a copy still coming down.
    phase: str
    download: str
    #: How far it has got, for telling a stuck download from a slow one.
    amount: int | None
    #: Found, and waiting out the tool's delay before it starts downloading.
    delayed: bool


def _snapshot(medium: str, tool: arr.Arr) -> dict[str, phases.Assessment]:
    deadline = time.monotonic() + _BUDGET_SECONDS
    with _client(tool) as client:
        queue = _read(client, "/queue/details", deadline)
        library = _read(client, f"/{tool.resource}", deadline)
    if not isinstance(queue, list) or not isinstance(library, list):
        raise ValueError("unreadable queue snapshot")
    owner_field = "movieId" if medium == radarr.MEDIUM else "seriesId"
    # A download refused only for how its release was named is finished here
    # rather than left for a person, and is being added until that is over.
    importing = blocked_imports.look(medium, tool, queue)
    entries = []
    for item in queue:
        entry = (_entry(medium, item, owner_field, importing)
                 if isinstance(item, dict) else None)
        if entry is not None:
            entries.append(entry)
    # Only a copy still coming down can stand still. A delayed one has not
    # started, so it is not watched.
    amounts = {}
    for entry in entries:
        if not entry.phase and not entry.delayed and entry.amount is not None:
            amounts[entry.download] = entry.amount
    now = time.time()
    unmoved = phases.unmoved_since(amounts, now)
    if medium == radarr.MEDIUM:
        return _assess_films(library, entries, unmoved, now)
    return _assess_series(library, entries, unmoved, now)


def _entry(medium: str, item: dict, owner_field: str,
           importing: set[str]) -> _Entry | None:
    state = str(item.get("trackedDownloadState") or "").lower()
    status = str(item.get("status") or "").lower()
    if state in ("imported", "ignored"):
        # Done with, or set aside by hand: the film's or series' own files say
        # the rest.
        return None
    if state in ("failed", "failedpending") or status == "failed":
        phase = phases.FAILED
    elif blocked_imports.refused(item):
        phase = (phases.IMPORTING if item.get("downloadId") in importing
                 else phases.IMPORT_BLOCKED)
    elif state in ("importpending", "importing") or status == "completed":
        phase = phases.IMPORTING
    else:
        phase = ""
    queue_id = item.get("id")
    # The download client's id where there is one. An entry without one, such
    # as a release waiting out a delay, is a download of its own.
    download = item.get("downloadId")
    if isinstance(download, str) and download:
        key = f"{medium}:{download}"
    else:
        key = f"{medium}-queue:{queue_id}"
    size = item.get("size")
    left = item.get("sizeleft")
    amount = None
    if _number(size) and _number(left):
        amount = round(size - left)
    # A series' entries are counted by episode; one release can hold several.
    part = queue_id
    if medium == sonarr.MEDIUM and item.get("episodeId"):
        part = item["episodeId"]
    return _Entry(item.get(owner_field), part, phase, key, amount,
                  status == "delay")


def _number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _worst(entries: list[_Entry], unmoved: dict[str, float],
           now: float) -> tuple[str, _Entry, int]:
    """The worst phase among one title's entries, the entry that has it, and how many parts share it."""
    # Each entry's phase, with whether one still coming down has stood still.
    reckoned = []
    for entry in entries:
        phase = entry.phase
        if not phase:
            stuck = not entry.delayed and phases.stalled(unmoved.get(entry.download), now)
            phase = phases.STALLED if stuck else phases.DOWNLOADING
        reckoned.append((phase, entry))
    # Worst first, and among equals the same download every time, so a notice
    # about it is always about the same one.
    reckoned.sort(key=lambda pair: (_WORST_FIRST.index(pair[0]), pair[1].download))
    worst_phase, worst_entry = reckoned[0]
    parts = {entry.part for phase, entry in reckoned if phase == worst_phase}
    return worst_phase, worst_entry, len(parts)


def _by_owner(entries: list[_Entry]) -> dict[object, list[_Entry]]:
    grouped: dict[object, list[_Entry]] = {}
    for entry in entries:
        grouped.setdefault(entry.owner, []).append(entry)
    return grouped


def _provider_id(row: dict, field: str) -> str:
    value = row.get(field)
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return str(value)
    return ""


def _assess_films(films: list, entries: list[_Entry], unmoved: dict[str, float],
                  now: float) -> dict[str, phases.Assessment]:
    queued = _by_owner(entries)
    assessed = {}
    for film in films:
        if not isinstance(film, dict) or not (tmdb := _provider_id(film, "tmdbId")):
            continue
        key = radarr.item_key(tmdb)
        if found := queued.get(film.get("id")):
            phase, entry, _ = _worst(found, unmoved, now)
            sentence = ("A copy was found and will download shortly."
                        if phase == phases.DOWNLOADING and entry.delayed else None)
            assessed[key] = phases.assessed(phase, sentence, entry.download)
        elif film.get("hasFile") is True:
            assessed[key] = phases.assessed(phases.WAITING_FOR_LIBRARY)
        elif film.get("isAvailable") is False:
            assessed[key] = phases.assessed(phases.NOT_RELEASED, _film_release(film))
        elif film.get("monitored") is True:
            assessed[key] = phases.assessed(phases.NOTHING_FOUND)
    return assessed


def _film_release(film: dict) -> str:
    """Not out yet, and when it is due where Radarr knows. Downloads follow a digital or disc release."""
    today = datetime.now(timezone.utc).date()
    due = sorted(day for day in (_calendar_day(film.get(field))
                                 for field in ("digitalRelease", "physicalRelease"))
                 if day is not None and day > today)
    if due:
        return f"Not out on digital or disc yet. It is due on {due[0].isoformat()}."
    return "Not out on digital or disc yet."


def _calendar_day(stamp: object) -> date | None:
    """The day a Radarr release stamp names, or None for anything that is not a real one.

    Only a date this parses is ever said: the stamp is Radarr's text.
    """
    if not isinstance(stamp, str):
        return None
    try:
        return date.fromisoformat(stamp[:10])
    except ValueError:
        return None


def _episodes(count: int) -> str:
    return f"{count} episode" if count == 1 else f"{count} episodes"


def _series_sentence(phase: str, count: int, delayed: bool) -> str:
    """A series' phase, said of the episodes in it, since a series arrives in pieces."""
    one = count == 1
    episodes = _episodes(count)
    if phase == phases.DOWNLOADING:
        found = f"{episodes} {'was' if one else 'were'} found and "
        if delayed:
            return found + "will download shortly."
        return found + f"{'is' if one else 'are'} downloading."
    if phase == phases.STALLED:
        return (f"{episodes} {'was' if one else 'were'} found, but "
                f"{'has' if one else 'have'} made no progress downloading in over "
                f"{phases.stalled_hours()}.")
    if phase == phases.IMPORTING:
        return (f"{episodes} {'is' if one else 'are'} downloaded and being "
                "added to the library.")
    if phase == phases.IMPORT_BLOCKED:
        return (f"{episodes} finished downloading but could not be added to the "
                f"library. A keyholder needs to check {'it' if one else 'them'}.")
    return f"The download of {episodes} failed."


def _assess_series(shows: list, entries: list[_Entry], unmoved: dict[str, float],
                   now: float) -> dict[str, phases.Assessment]:
    queued = _by_owner(entries)
    assessed = {}
    for show in shows:
        if not isinstance(show, dict) or not (tvdb := _provider_id(show, "tvdbId")):
            continue
        key = sonarr.item_key(tvdb)
        if found := queued.get(show.get("id")):
            phase, entry, count = _worst(found, unmoved, now)
            assessed[key] = phases.assessed(
                phase, _series_sentence(phase, count, entry.delayed), entry.download)
            continue
        have = episode_totals.regular(show, "episodeFileCount")
        aired = episode_totals.regular(show)
        if not isinstance(have, int) or not isinstance(aired, int):
            continue
        if aired > 0 and have >= aired:
            assessed[key] = phases.assessed(
                phases.WAITING_FOR_LIBRARY,
                "The episodes out so far are downloaded. Waiting for them to "
                "appear in the library.")
        elif aired == 0:
            if show.get("status") == "upcoming":
                assessed[key] = phases.assessed(phases.NOT_RELEASED,
                                                "No episodes are out yet.")
        elif show.get("monitored") is True:
            assessed[key] = phases.assessed(
                phases.NOTHING_FOUND,
                "No usable copy of the missing episodes found yet. A new "
                "release is picked up as soon as one appears.")
    return assessed
