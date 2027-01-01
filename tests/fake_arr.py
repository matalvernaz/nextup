"""A fake Radarr and Sonarr for tests, answering as the real ones did on 2027-01-01.

The queue entries, the reading of a release's name and the command that has a
tool go through a download are Sonarr 5's and Radarr's own, trimmed. Like the
real tools, a fake keeps a download in its queue, still refused, until the
import it was asked for is over (`Tool.finish`), and for good where that
import took nothing.

Importing this points `radarr.backend` and `sonarr.backend` at the fakes, so
it is imported after `harness.setup`, like anything else of the app's.
"""
import dataclasses
import json
import time

import httpx

from app import arr, blocked_imports, radarr, sonarr

#: The reading of the clock the checks start from, and the gaps they step it
#: by. The real clock's, since the looks made through `queue_details` read it.
T0 = time.monotonic()
MINUTE = 60
HOUR = 3600

BY_ID = ("Found matching series via grab history, but release was matched to series "
         "by ID. Automatic import is not possible. See the FAQ for details.")
FILM_BY_ID = ("Found matching movie via grab history, but release was matched to "
              "movie by ID. Manual Import required.")


class Tool:
    """A fake Radarr or Sonarr: its queue, its titles, and the imports it was asked for."""

    def __init__(self, owner_field: str) -> None:
        self.owner_field = owner_field
        self.queue: list[dict] = []
        #: The films or series it has, by its own id.
        self.titles: dict[int, dict] = {}
        #: How it reads each release's name, by that name.
        self.readings: dict[str, dict] = {}
        self.commands: list[dict] = []
        self.asked: list[tuple[str, str]] = []
        #: Paths it answers 503 for.
        self.down: set[str] = set()
        #: Whether it takes a command and answers with nothing to read.
        self.mute = False

    def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v3")
        self.asked.append((request.method, path))
        if path in self.down:
            return httpx.Response(503)
        if request.method == "POST" and path == "/command":
            body = json.loads(request.content)
            command = {"id": 1626236 + len(self.commands), "name": body.get("name"),
                       "status": "started", "result": "unknown", "body": body}
            self.commands.append(command)
            return httpx.Response(201) if self.mute else httpx.Response(201, json=command)
        return self.read(path, request.url.params)

    def read(self, path: str, params) -> httpx.Response:
        if path == "/queue/details":
            return httpx.Response(200, json=self.queue)
        if path in ("/series", "/movie"):
            return httpx.Response(200, json=list(self.titles.values()))
        if path == "/parse":
            return httpx.Response(200, json=self.readings.get(params.get("title"), {}))
        kind, _, number = path.strip("/").partition("/")
        if kind == "command":
            found = [command for command in self.commands if str(command["id"]) == number]
            return httpx.Response(200, json=found[0]) if found else httpx.Response(404)
        if kind in ("series", "movie") and number.isdigit() and int(number) in self.titles:
            return httpx.Response(200, json=self.titles[int(number)])
        return httpx.Response(404)

    def finish(self, status: str = "completed", imported: bool = True) -> None:
        """The tool reaches the end of every import it is running.

        A real one marks a download imported only then, and only then do its
        entries leave the queue. One that imported nothing still completes,
        calls the result unsuccessful, and leaves the download as it was.
        """
        for command in self.commands:
            if command["status"] != "started":
                continue
            command["status"] = status
            command["result"] = "successful" if imported else "unsuccessful"
            if imported:
                done = command["body"].get("downloadClientId")
                self.queue = [entry for entry in self.queue
                              if entry.get("downloadId") != done]

    def asked_to_import(self) -> list[dict]:
        """What it was sent each time it was asked to go through a download."""
        return [command["body"] for command in self.commands]

    def reads_of(self, path: str) -> int:
        return sum(1 for _, asked in self.asked if asked == path)

    def refuse(self, owner: int, download: str, release: str, said=(BY_ID,),
               **extra) -> dict:
        """Queue a finished download the tool will not import, with what it says of it."""
        entry = {"id": 9001 + len(self.queue), self.owner_field: owner,
                 "downloadId": download,
                 "title": release, "status": "completed",
                 "trackedDownloadStatus": "warning",
                 "trackedDownloadState": "importBlocked",
                 "size": 1986706810, "sizeleft": 0,
                 "outputPath": f"/downloads/completed/{release}",
                 "errorMessage": "PAR Status: NONE - Unpack Status: SUCCESS",
                 "statusMessages": [{"title": release, "messages": list(said)}],
                 **extra}
        self.queue.append(entry)
        return entry

    def clear(self) -> None:
        self.queue.clear()
        self.commands.clear()
        self.asked.clear()
        self.down.clear()
        self.mute = False


SONARR = Tool("seriesId")
RADARR = Tool("movieId")
TOOLS = {"sonarr.invalid": SONARR, "radarr.invalid": RADARR}


def answered(request: httpx.Request) -> httpx.Response:
    """The tool a request is for answers it, streamed, as the real ones do."""
    response = TOOLS[request.url.host].answer(request)
    return httpx.Response(response.status_code, headers=response.headers,
                          stream=httpx.ByteStream(response.content))


class Answered(arr.Arr):
    """The real backend, with its requests answered by the fake tools."""

    def client(self, timeout=None):
        return httpx.Client(base_url=self.url.rstrip("/") + "/api/v3",
                            transport=httpx.MockTransport(answered))


real_radarr, real_sonarr = radarr.backend, sonarr.backend
radarr.backend = lambda: Answered(*dataclasses.astuple(real_radarr()))
sonarr.backend = lambda: Answered(*dataclasses.astuple(real_sonarr()))


def look(medium: str, at: float = T0) -> set[str]:
    """One look at a tool's queue as it stands, at this reading of the clock."""
    tool = sonarr.backend() if medium == "series" else radarr.backend()
    fake = SONARR if medium == "series" else RADARR
    try:
        return blocked_imports.look(medium, tool, list(fake.queue), now=at)
    except Exception as exc:  # noqa: BLE001 - it promises never to raise, and a
        # broken promise should fail the check that met it, not end the run.
        return {f"raised {type(exc).__name__}"}


def start_over() -> None:
    SONARR.clear()
    RADARR.clear()
    for memory in (blocked_imports._asked, blocked_imports._left,
                   blocked_imports._unanswered):
        memory.clear()


def episode(number: int) -> int:
    """Sonarr's id for one episode of the series."""
    return 44525 + number


def wonders(number: int, release_as: str = "The.Wonders.of.the.World.I.Cant.See") -> str:
    """Queue one refused episode of the series, as Sonarr had it. Its download's id."""
    release = f"{release_as}.S01E{number:02d}.1080p.WEB.h264-FaiLED"
    download = f"nzb{number}"
    SONARR.refuse(134, download, release, episodeId=episode(number))
    return download


def reads_as(release_title: str, year: int = 0) -> dict:
    """How Sonarr reads a release's name."""
    return {"parsedEpisodeInfo": {
        "seriesTitle": release_title,
        "seriesTitleInfo": {"title": release_title, "titleWithoutYear": release_title,
                            "year": year}}}


SONARR.titles[134] = {
    "id": 134, "tvdbId": 432335, "title": "Wonders of the World I Can't See",
    "year": 2023, "alternateTitles": [], "monitored": True, "status": "ended",
    "statistics": {"episodeFileCount": 0, "episodeCount": 4}}
for number in (1, 2, 3, 4):
    SONARR.readings[f"The.Wonders.of.the.World.I.Cant.See.S01E{number:02d}"
                    ".1080p.WEB.h264-FaiLED"] = reads_as("The Wonders of the World I Cant See")


RADARR.titles[95] = {
    "id": 95, "tmdbId": 129, "title": "Spirited Away",
    "originalTitle": "Sen to Chihiro no Kamikakushi", "year": 2001, "secondaryYear": 2002,
    "alternateTitles": [{"title": "El viatge de Chihiro"}],
    "monitored": True, "isAvailable": True, "hasFile": False}


def film(release: str, titles: list[str], year: int) -> str:
    """Queue the film's refused download under this release name. Its download's id."""
    RADARR.refuse(95, "film1", release, said=(FILM_BY_ID,))
    RADARR.readings[release] = {"parsedMovieInfo": {"movieTitles": titles, "year": year}}
    return "film1"
