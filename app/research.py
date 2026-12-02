"""Searching again for waiting films and series nothing usable has been found for.

Radarr and Sonarr search once, when something is asked for, and after that only
take new releases from their feeds as they appear. A copy that was out all along
and missed (an indexer down that hour, one added since) was never searched for
again, so a request could wait for ever on a release that was there to be had.
Asked whether this should search again the way the music side does: "Yes, build
it" (Matt, 2026-12-02), for six series then waiting on episodes nobody had found.

A waiting request whose phase is `phases.NOTHING_FOUND` is searched for again a
day after it was asked for, two days after that, then four, then every week
(`SCHEDULE_DAYS`). Only what somebody asked for themselves, not the rows of an
imported list, and a few a pass (`config.RESEARCH_PER_PASS`), the longest waiting
first, so the indexers barely notice. Everybody waiting on one film is one
search. A film or series in any other phase is left alone: downloading, stuck or
refused is the tools' and the trouble notices' business, and one not out yet has
nothing to find.

The list says when the next search is (`next_search`), after what the tool says.
"""
import math
import sqlite3
import threading
import time

import httpx

from . import config, logs, phases, queue_details, radarr, sonarr, store

log = logs.get("research")

#: Days from the request to the first search again, then from each to the next.
#: The last is repeated for as long as nothing is found.
SCHEDULE_DAYS = (1, 2, 4, 7)

DAY = 86400

#: The media searched for again.
_MEDIA = (radarr.MEDIUM, sonarr.MEDIUM)


def due_at(requested_at: float, searches: int, searched_at: float | None) -> float:
    """When a waiting film or series is next searched for again.

    From the request until the first search again, and from the last one after
    that: the gap grows from a day to a week and stays there.
    """
    gap = SCHEDULE_DAYS[min(searches, len(SCHEDULE_DAYS) - 1)] * DAY
    start = searched_at if searches and searched_at is not None else requested_at
    return start + gap


def next_search(due: float, now: float) -> str:
    """When the next search is, as the list says it, in the words the music
    list uses: in whole days, since a pass runs once an hour and takes a few
    at a time, so anything finer would be a promise it does not keep."""
    if due <= now:
        return "Searching again soon."
    days = math.ceil((due - now) / DAY)
    if days <= 1:
        return "Next search within a day."
    return f"Next search in {days} days."


def run_pass(now: float | None = None) -> list[tuple[str, str]]:
    """Search again for each waiting film and series whose turn has come.

    Those nothing usable has been found for, as their tool says now; a tool
    that cannot be read this pass leaves its requests for the next one, since
    not knowing is not a reason to search. Returns (medium, item key) for each
    search asked for.
    """
    now = time.time() if now is None else now
    store.forget_searches_again()
    rows = store.waiting_to_search_again(_MEDIA)
    if not rows:
        return []
    assessed = {}
    for medium in {row["medium"] for row in rows}:
        snapshot = queue_details.assess_now(medium)
        if snapshot is None:
            log.info("search again: %s cannot be read now; its requests wait", medium)
            continue
        assessed[medium] = snapshot
    due = []
    for row in rows:
        found = assessed.get(row["medium"], {}).get(row["item_key"])
        if found is None or found.phase != phases.NOTHING_FOUND:
            continue
        when = due_at(row["requested_at"], row["searches"], row["searched_at"])
        if when <= now:
            due.append((when, row))
    due.sort(key=lambda pair: pair[0])
    searched = []
    for _, row in due[:max(0, config.RESEARCH_PER_PASS)]:
        if _search(row["medium"], row["item_key"]):
            store.record_search_again(row["medium"], row["item_key"], now)
            searched.append((row["medium"], row["item_key"]))
            log.info("searched again medium=%s key=%s search=%d title=%r",
                     row["medium"], row["item_key"], row["searches"] + 1, row["title"])
    if len(due) > len(searched):
        log.info("search again: %d due, %d asked for this pass",
                 len(due), len(searched))
    return searched


def _search(medium: str, item_key: str) -> bool:
    """Ask the tool to search for one film or series now. Whether it took the ask.

    The tool's own id is read fresh: a request made while the film was already
    in Radarr kept none, and one removed and added again since has a new one.
    """
    tool = radarr.backend() if medium == radarr.MEDIUM else sonarr.backend()
    if not tool.configured:
        return False
    provider_id = item_key.split(":", 1)[1] if ":" in item_key else ""
    row = tool.existing(provider_id) if provider_id else None
    if not row or not isinstance(row.get("id"), int):
        log.warning("search again: %s has no %s, or did not say; not searched",
                    tool.name, item_key)
        return False
    command = ({"name": "MoviesSearch", "movieIds": [row["id"]]}
               if medium == radarr.MEDIUM
               else {"name": "SeriesSearch", "seriesId": row["id"]})
    try:
        with tool.client() as client:
            client.post("/command", json=command).raise_for_status()
    except httpx.HTTPStatusError as exc:
        log.warning("search again: %s refused the search for %s (HTTP %d)",
                    tool.name, item_key, exc.response.status_code)
        return False
    except httpx.HTTPError as exc:
        log.warning("search again: %s did not answer the search for %s (%s)",
                    tool.name, item_key, type(exc).__name__)
        return False
    return True


def schedule(rows: list[dict]) -> dict[tuple[str, str], float]:
    """When each of these list rows' films and series is next searched for again.

    For the list (`queue_details.enrich`), which says it after what the tool
    says. Empty where searching again is off, or the database cannot say: the
    rest of a row's explanation does not depend on it.
    """
    if not config.RESEARCH_PASS_SECONDS:
        return {}
    wanted = {(row.get("medium"), row.get("itemKey")) for row in rows}
    try:
        waiting = store.waiting_to_search_again(_MEDIA)
    except sqlite3.Error as exc:
        log.warning("search again: schedule not read (%s)", exc)
        return {}
    return {(row["medium"], row["item_key"]):
            due_at(row["requested_at"], row["searches"], row["searched_at"])
            for row in waiting if (row["medium"], row["item_key"]) in wanted}


def watch() -> None:
    """Start searching again on the schedule, where it is on."""
    if not config.RESEARCH_PASS_SECONDS:
        log.info("search again: off")
        return
    threading.Thread(target=_loop, name="research", daemon=True).start()
    log.info("search again: looked at every %d s, %d a pass at most",
             config.RESEARCH_PASS_SECONDS, config.RESEARCH_PER_PASS)


def _loop() -> None:
    while True:
        time.sleep(config.RESEARCH_PASS_SECONDS)
        try:
            run_pass()
        except Exception as exc:  # noqa: BLE001 - the thread must not die, or
            # waiting requests silently stop being searched for again.
            log.warning("search again pass failed: %s", exc)
