"""Waiting films and series nothing usable was found for are searched for again.

2026-12-02: six series had waited weeks on episodes nobody had found. Radarr and
Sonarr search once, when a request is added, and after that only take new
releases from their feeds, so a copy that was there all along and missed the
first time was never looked for again. Asked whether NextUp should search again
the way the music side does, Matt: "Yes, build it". A day after the request,
two days after that, four, then every week; only what somebody asked for
themselves, a few an hour, and the list says when the next search is.
"""
import dataclasses
import json
import threading

import httpx

import harness

harness.setup(
    RADARR_URL="http://radarr.invalid", RADARR_API_KEY="k",
    RADARR_QUALITY_PROFILE_ID="4",
    SONARR_URL="http://sonarr.invalid", SONARR_API_KEY="k",
    SONARR_QUALITY_PROFILE_ID="4",
    JELLYFIN_USER="",
)

from app import arr, config, phases, queue_details, radarr, research, sonarr, store  # noqa: E402

check = harness.Check("search again")
store.init()

DAY = 86400
HOUR = 3600
T0 = 1_800_000_000.0

#: What each tool says now about each request, by medium; None for a tool that
#: cannot be read.
NOW: dict[str, dict | None] = {"movie": {}, "series": {}}
queue_details.assess_now = lambda medium: NOW.get(medium)
queue_details._current = lambda medium: NOW.get(medium) or {}

#: Each tool's own id for a film or series, by the catalogue's id.
LIBRARY = {"Radarr": {}, "Sonarr": {}}
#: The commands each tool was sent.
COMMANDS: list[tuple[str, dict]] = []
#: Tools that refuse every command.
REFUSING: set[str] = set()


def tool_answers(request: httpx.Request) -> httpx.Response:
    """Radarr's and Sonarr's own API, as far as searching again uses it."""
    name = "Radarr" if request.url.host == "radarr.invalid" else "Sonarr"
    field = "tmdbId" if name == "Radarr" else "tvdbId"
    if request.method == "GET" and request.url.path in ("/api/v3/movie", "/api/v3/series"):
        # The filtered collection: only the matching row, or none.
        wanted = request.url.params.get(field, "")
        own = LIBRARY[name].get(wanted)
        return httpx.Response(200, json=[{"id": own, field: int(wanted)}] if own else [])
    if request.method == "POST" and request.url.path == "/api/v3/command":
        if name in REFUSING:
            return httpx.Response(500, json={"message": "Database is locked"})
        body = json.loads(request.content)
        COMMANDS.append((name, body))
        return httpx.Response(201, json={"id": len(COMMANDS), "name": body["name"],
                                         "status": "queued"})
    return httpx.Response(404)


class Answered(arr.Arr):
    """The real backend, with its requests answered by `tool_answers`."""

    def client(self, timeout=None):
        return httpx.Client(base_url=self.url.rstrip("/") + "/api/v3",
                            transport=httpx.MockTransport(tool_answers))


real_radarr, real_sonarr = radarr.backend, sonarr.backend
radarr.backend = lambda: Answered(*dataclasses.astuple(real_radarr()))
sonarr.backend = lambda: Answered(*dataclasses.astuple(real_sonarr()))


def ask(user, medium, key, title, asked_at, allowance=""):
    store.record(user, medium, key, medium, title, "", 1, "", allowance=allowance)
    with store.db() as conn:
        conn.execute("UPDATE requests SET requested_at=? WHERE user_key=? AND medium=? "
                     "AND item_key=?", (asked_at, user, medium, key))


def done(medium, key):
    with store.db() as conn:
        conn.execute("DELETE FROM requests WHERE medium=? AND item_key=?", (medium, key))
        conn.execute("DELETE FROM research WHERE medium=? AND item_key=?", (medium, key))
    NOW[medium].pop(key, None)


def searches(medium, key):
    with store.db() as conn:
        row = conn.execute("SELECT searches FROM research WHERE medium=? AND item_key=?",
                           (medium, key)).fetchone()
    return row["searches"] if row else 0


def passes(start, end, step=HOUR):
    """Run a pass every `step` from `start` to `end`; when each search was asked for."""
    when = []
    at = start
    while at <= end:
        for searched in research.run_pass(now=at):
            when.append((searched, at))
        at += step
    return when


NOTHING_FOUND = phases.assessed(phases.NOTHING_FOUND)
#: What Sonarr's word on a series nothing usable was found for says (`queue_details`).
SERIES_NOTHING = ("No usable copy of the missing episodes found yet. A new release is "
                  "picked up as soon as one appears.")

# --- the schedule -----------------------------------------------------------------

check.equal([research.due_at(T0, 0, None) - T0,
             research.due_at(T0, 1, T0 + 5 * DAY) - T0,
             research.due_at(T0, 2, T0 + 5 * DAY) - T0,
             research.due_at(T0, 3, T0 + 5 * DAY) - T0,
             research.due_at(T0, 9, T0 + 5 * DAY) - T0],
            [1 * DAY, 7 * DAY, 9 * DAY, 12 * DAY, 12 * DAY],
            "a day after the request, then two days after the search, four, and a week "
            "from then on")

# --- one film, searched again on the schedule ---------------------------------------

ask("u-kid", "movie", "tmdb:1", "Film One", T0)
LIBRARY["Radarr"]["1"] = 101
NOW["movie"]["tmdb:1"] = NOTHING_FOUND
check.equal(research.run_pass(now=T0 + 23 * HOUR), [],
            "not searched again the day it was asked for: the tool searched then")
check.equal(COMMANDS, [], "and the tool is sent nothing")
when = passes(T0 + 23 * HOUR, T0 + 30 * DAY)
check.equal([(at - T0) / DAY for _, at in when], [1, 3, 7, 14, 21, 28],
            "searched a day after the request, then two days later, four, and weekly")
check.equal(COMMANDS[0], ("Radarr", {"name": "MoviesSearch", "movieIds": [101]}),
            "a film is searched for by Radarr's own id for it")
check.equal(len(COMMANDS), 6, "one command a search")
check.equal(searches("movie", "tmdb:1"), 6, "each one counted")
done("movie", "tmdb:1")
COMMANDS.clear()

# --- only what nothing usable has been found for --------------------------------------

others = {
    "tmdb:2": phases.assessed(phases.DOWNLOADING, download="movie:d2"),
    "tmdb:3": phases.assessed(phases.FAILED, download="movie:d3"),
    "tmdb:4": phases.assessed(phases.NOT_RELEASED),
    "tmdb:5": phases.assessed(phases.STALLED, download="movie:d5"),
    "tmdb:6": phases.assessed(phases.WAITING_FOR_LIBRARY),
    "tmdb:7": phases.assessed(phases.IMPORT_BLOCKED, download="movie:d7"),
    "tmdb:8": phases.assessed(phases.IMPORTING, download="movie:d8"),
}
for key in [*others, "tmdb:9"]:
    ask("u-kid", "movie", key, f"Film {key}", T0 - 40 * DAY)
    LIBRARY["Radarr"][key.split(":")[1]] = 200 + int(key.split(":")[1])
NOW["movie"].update(others)
check.equal(research.run_pass(now=T0), [],
            "downloading, stuck, failed, refused, being added, in place or not out "
            "yet: none is searched again, nor one the tool does not list")
check.equal(COMMANDS, [], "the tool is sent nothing")
for key in [*others, "tmdb:9"]:
    done("movie", key)

# --- what an imported list asked for is not searched again ----------------------------

ask("u-kid", "movie", "tmdb:10", "Listed Film", T0 - 40 * DAY, allowance=store.IMPORT_POOL)
LIBRARY["Radarr"]["10"] = 110
NOW["movie"]["tmdb:10"] = NOTHING_FOUND
check.equal(research.run_pass(now=T0), [], "a row of an imported list is not searched again")
ask("u-dad", "movie", "tmdb:10", "Listed Film", T0 - 12 * HOUR)
check.equal(research.run_pass(now=T0), [],
            "somebody asking for it themselves: a day from when they asked, not when "
            "the list did")
check.equal(research.run_pass(now=T0 + 12 * HOUR), [("movie", "tmdb:10")],
            "and then it is searched again")
store.forget("u-dad", "movie", "tmdb:10")
research.run_pass(now=T0 + 13 * HOUR)
check.equal(searches("movie", "tmdb:10"), 0,
            "once only the list still has it, its searches are forgotten, so asking "
            "again later starts the schedule over")
done("movie", "tmdb:10")
COMMANDS.clear()

# --- everybody waiting on one film is one search ------------------------------------

ask("u-kid", "movie", "tmdb:11", "Shared Film", T0 - 12 * HOUR)
ask("u-dad", "movie", "tmdb:11", "Shared Film", T0 - 2 * DAY)
ask("u-mum", "movie", "tmdb:11", "Shared Film", T0 - 3 * DAY)
LIBRARY["Radarr"]["11"] = 111
NOW["movie"]["tmdb:11"] = NOTHING_FOUND
check.equal(research.run_pass(now=T0), [("movie", "tmdb:11")],
            "searched once, a day after the first of them asked")
check.equal(COMMANDS, [("Radarr", {"name": "MoviesSearch", "movieIds": [111]})],
            "one command for all three of them")
check.equal(searches("movie", "tmdb:11"), 1, "and counted once")
done("movie", "tmdb:11")
COMMANDS.clear()

# --- a series -----------------------------------------------------------------------

ask("u-kid", "series", "tvdb:81189", "A Series", T0 - 10 * DAY)
LIBRARY["Sonarr"]["81189"] = 7
NOW["series"]["tvdb:81189"] = phases.assessed(phases.NOTHING_FOUND, SERIES_NOTHING)
check.equal(research.run_pass(now=T0), [("series", "tvdb:81189")],
            "a series nothing usable was found for is searched again")
check.equal(COMMANDS, [("Sonarr", {"name": "SeriesSearch", "seriesId": 7})],
            "by Sonarr's own id for it, which searches for every missing episode")
done("series", "tvdb:81189")
COMMANDS.clear()

# --- a few a pass, the longest waiting first ----------------------------------------

config.RESEARCH_PER_PASS = 5
for number in range(20, 27):
    key = f"tmdb:{number}"
    # Film 20 has waited longest.
    ask("u-kid", "movie", key, f"Film {number}", T0 - (60 - number) * DAY)
    LIBRARY["Radarr"][str(number)] = 300 + number
    NOW["movie"][key] = NOTHING_FOUND
first = research.run_pass(now=T0)
check.equal([key for _, key in first], [f"tmdb:{n}" for n in range(20, 25)],
            "five a pass, the longest waiting first")
second = research.run_pass(now=T0 + HOUR)
check.equal([key for _, key in second], ["tmdb:25", "tmdb:26"],
            "and the rest the pass after")
for number in range(20, 27):
    done("movie", f"tmdb:{number}")
COMMANDS.clear()

# --- a tool that cannot be read, or will not search, or has lost it ---------------------

ask("u-kid", "movie", "tmdb:30", "Film Thirty", T0 - 3 * DAY)
LIBRARY["Radarr"]["30"] = 130
NOW["movie"]["tmdb:30"] = NOTHING_FOUND
NOW["movie"], readable = None, NOW["movie"]
check.equal(research.run_pass(now=T0), [],
            "a tool that cannot be read now searches nothing: not knowing is no reason")
NOW["movie"] = readable
REFUSING.add("Radarr")
check.equal(research.run_pass(now=T0 + HOUR), [], "a tool that refuses the search")
check.equal(searches("movie", "tmdb:30"), 0, "is not counted as having searched")
REFUSING.clear()
check.equal(research.run_pass(now=T0 + 2 * HOUR), [("movie", "tmdb:30")],
            "and is asked again the next pass")
del LIBRARY["Radarr"]["30"]
check.equal(research.run_pass(now=T0 + 3 * DAY), [],
            "a film the tool no longer has is not searched for")
check.equal(searches("movie", "tmdb:30"), 1, "nor counted")
done("movie", "tmdb:30")
COMMANDS.clear()

# --- arrived, then asked for again ---------------------------------------------------

ask("u-kid", "movie", "tmdb:40", "Film Forty", T0 - 10 * DAY)
LIBRARY["Radarr"]["40"] = 140
NOW["movie"]["tmdb:40"] = NOTHING_FOUND
research.run_pass(now=T0)
research.run_pass(now=T0 + 3 * DAY)
check.equal(searches("movie", "tmdb:40"), 2, "searched twice while it waited")
store.mark_arrived("u-kid", "movie", {"tmdb:40"})
research.run_pass(now=T0 + 4 * DAY)
check.equal(searches("movie", "tmdb:40"), 0, "arrived, its searches are forgotten")
store.forget("u-kid", "movie", "tmdb:40")
ask("u-kid", "movie", "tmdb:40", "Film Forty", T0 + 20 * DAY)
check.equal(research.run_pass(now=T0 + 20 * DAY + 23 * HOUR), [],
            "asked for again later, it is not searched again the same day")
check.equal(research.run_pass(now=T0 + 21 * DAY), [("movie", "tmdb:40")],
            "but a day after, as a new request is")
done("movie", "tmdb:40")
COMMANDS.clear()

# --- what the list says ---------------------------------------------------------------

import time  # noqa: E402

now = time.time()
films = {
    "tmdb:50": now - 12 * HOUR,       # first search due in 12 hours
    "tmdb:51": now - 2 * DAY,         # overdue
    "tmdb:52": now - 2 * DAY + HOUR,  # searched below; next due in about 2 days
}
for key, asked_at in films.items():
    ask("u-kid", "movie", key, f"Film {key}", asked_at)
    NOW["movie"][key] = NOTHING_FOUND
store.record_search_again("movie", "tmdb:52", now - HOUR)
ask("u-kid", "movie", "tmdb:53", "Listed", now - 9 * DAY, allowance=store.IMPORT_POOL)
NOW["movie"]["tmdb:53"] = NOTHING_FOUND
ask("u-kid", "movie", "tmdb:54", "Coming Down", now - 9 * DAY)
NOW["movie"]["tmdb:54"] = phases.assessed(phases.DOWNLOADING, download="movie:d54")
ask("u-kid", "series", "tvdb:55", "A Series", now - 4 * DAY)
NOW["series"]["tvdb:55"] = phases.assessed(phases.NOTHING_FOUND, SERIES_NOTHING)
store.record_search_again("series", "tvdb:55", now - 3 * DAY)
store.record_search_again("series", "tvdb:55", now - 1 * DAY)


def details():
    rows = [{"medium": medium, "itemKey": key, "state": "still_looking"}
            for medium, keys in (("movie", ["tmdb:50", "tmdb:51", "tmdb:52", "tmdb:53",
                                            "tmdb:54"]),
                                 ("series", ["tvdb:55"]))
            for key in keys]
    return {row["itemKey"]: row.get("detail") for row in queue_details.enrich(rows)}


said = details()
nothing = phases.SENTENCES[phases.NOTHING_FOUND]
check.equal(said["tmdb:50"], f"{nothing} Next search within a day.",
            "the first search, due later today")
check.equal(said["tmdb:51"], f"{nothing} Searching again soon.", "one already due")
check.equal(said["tmdb:52"], f"{nothing} Next search in 2 days.",
            "two days after the first search")
check.equal(said["tvdb:55"], f"{SERIES_NOTHING} Next search in 3 days.",
            "four days after the second, for a series")
check.equal(said["tmdb:53"], nothing, "a row only an imported list has says nothing of it")
check.equal(said["tmdb:54"], phases.SENTENCES[phases.DOWNLOADING],
            "nor one found and downloading")

config.RESEARCH_PASS_SECONDS = 0
check.equal(details()["tmdb:51"], nothing, "searching again turned off, nothing is promised")
before = {thread.name for thread in threading.enumerate()}
research.watch()
check.that("research" not in {thread.name for thread in threading.enumerate()} - before,
           "and nothing runs")
config.RESEARCH_PASS_SECONDS = 3600

harness.cleanup()
raise SystemExit(check.report())
