"""Finishing an import Radarr or Sonarr refused only because of how a release was named.

Both tools find a release by the film's or series' id, download it, and then
check its name against the title as they spell it. Where the two differ they
refuse to add the files and say a person has to: "release was matched to
series by ID. Automatic import is not possible". The check is theirs to make,
since an indexer that files a release under the wrong id would otherwise put
the wrong show in the library. But they keep a leading "The" when they
compare, so "The Wonders of the World I Cant See" was not "Wonders of the
World I Can't See", and four finished episodes sat for most of a day until
somebody asked where they were (2027-01-01).

This gives the second opinion the tool was waiting for, and only where it is
safe to give. A download qualifies when both of these hold:

* the tool's one complaint about it is that one (`_Kind.complaint`), so a
  download it refused for any other reason is not touched;
* the release's name, as the tool itself reads it, is the title or another
  name the tool has for it once a leading article, case, accents and
  punctuation are set aside, and a year on it is the title's year.

Nothing is imported from here. The tool is asked to go through the download
itself (`_Kind.command`, the command both tools keep for outside scripts), as
the film or series it was grabbed for. That is its own automatic import with
only the name check skipped: it still turns away a sample, a file that is no
upgrade, and an episode the release was not grabbed for, picks the file for
each episode, and moves or copies as it always would (a torrent still seeding
is copied, never moved). What it will not import stays refused for a person,
as before.

`look` is handed every queue read: the ones behind the request lists and the
trouble notices (`queue_details`), and this module's own every few minutes
(`run_pass`), for the download nobody is waiting on a list for. So a request
is never called refused before this has had its look, and one being finished
here reads as being added to the library.

What it remembers is kept in memory only. After a restart a download still
refused is looked at again. Both tools answer a repeated ask with the command
they are already running, and one made after that command ended goes through
the same checks: files already in the library are no upgrade.
"""
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable, NamedTuple

import httpx

from . import arr, config, itunes, logs, passes, radarr, sonarr

log = logs.get("blocked_imports")

#: Each ask of the tool is one small record, and its answer to a command comes
#: before the work starts.
_TIMEOUT = httpx.Timeout(20.0, connect=5.0)
#: How many looks a tool may fail to answer before the download is left for a
#: person. Until then it is not called refused: a hiccup is not news.
_MOST_LOOKS = 3
#: How long the tool may take over an import it accepted. A season copied to
#: slow storage is minutes; past this something is wrong and a person should
#: hear of it.
_IMPORT_LIMIT_SECONDS = 2 * 3600
#: How long after an import ends its download may still read as refused. Both
#: tools bring their queue up to date within a minute of an import.
_SETTLE_SECONDS = 180
#: What the tool calls a command it has not finished with (its `CommandStatus`).
_RUNNING = ("queued", "started")
#: A command the tool no longer has a record of, which it only drops once done.
_FORGOTTEN = "forgotten"
#: A leading article. The tools keep it when they compare a release's name with
#: a title, and the people who name releases add and drop it freely.
_ARTICLE = re.compile(r"^\s*(?:the|an|a)\s+", re.IGNORECASE)


class _Named(NamedTuple):
    """What a release or a title is called: every name it goes by, and the years it is dated."""

    titles: tuple[str, ...]
    years: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class _Kind:
    """What differs between a film in Radarr and a series in Sonarr, for this."""

    backend: Callable[[], arr.Arr]
    #: The field of a queue entry naming the film or series.
    owner_field: str
    #: The command that has the tool go through one download's folder as the
    #: film or series it was grabbed for (`DownloadedEpisodesCommandService`
    #: and `DownloadedMovieCommandService` in the tools' source).
    command: str
    #: What the tool says of a download refused for its name alone. From
    #: `CompletedDownloadService.Check` in each tool's source, the same words
    #: since 2021.
    complaint: str
    #: The names and year on a release, from the tool's reading of its name.
    release: Callable[[dict], _Named]
    #: The names and years of the film or series, from the tool's record of it.
    owner: Callable[[dict], _Named]
    #: Whether a release has to carry a year. A film's does: a film's title
    #: alone is shared with too many others to be the second opinion.
    year_needed: bool


class _Download(NamedTuple):
    """One refused download, and whose it is."""

    kind: _Kind
    tool: arr.Arr
    #: The medium and the download client's id: what this is remembered by.
    key: tuple[str, str]
    #: Its queue entries. A series has one for each episode in the download.
    entries: list[dict]

    @property
    def release(self) -> str:
        """The release's name, for the log and for the tool to read."""
        name = self.entries[0].get("title")
        return name if isinstance(name, str) else ""

    @property
    def folder(self) -> str:
        """Where the download client put it, as the tool sees the path."""
        where = self.entries[0].get("outputPath")
        return where if isinstance(where, str) else ""


class _Asked(NamedTuple):
    """An import the tool accepted."""

    #: The tool's id for the command, or None where it gave none.
    command: int | None
    at: float
    #: The release's name, for the log once its queue entries are gone.
    release: str
    #: When the tool was first seen to be done with it; None until then.
    ended_at: float | None = None


# One look at a time, network work included: two threads reading the same
# queue must not both ask for the same import.
_guard = threading.Lock()
#: Imports asked for, by download, until the download leaves the queue.
_asked: dict[tuple[str, str], _Asked] = {}
#: Downloads looked at and left for a person, and why.
_left: dict[tuple[str, str], str] = {}
#: How many looks at a download the tool has failed to answer.
_unanswered: dict[tuple[str, str], int] = {}


def _record(value) -> dict:
    """A JSON object from the tool, or an empty one for anything else it sent."""
    return value if isinstance(value, dict) else {}


def _rows(value) -> list:
    """A JSON list from the tool, or an empty one for anything else it sent."""
    return value if isinstance(value, list) else []


def _texts(*values) -> tuple[str, ...]:
    return tuple(value for value in values if isinstance(value, str) and value.strip())


def _whole(value) -> bool:
    """Whether a value is a real id or year: a whole number above zero."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _years(*values) -> tuple[int, ...]:
    return tuple(value for value in values if _whole(value))


def _other_names(row: dict) -> list:
    """The other names the tool has for a film or series."""
    return [_record(name).get("title") for name in _rows(row.get("alternateTitles"))]


def _series_release(parsed: dict) -> _Named:
    info = _record(parsed.get("parsedEpisodeInfo"))
    named = _record(info.get("seriesTitleInfo"))
    titles = _texts(named.get("title"), named.get("titleWithoutYear"),
                    info.get("seriesTitle"))
    return _Named(titles, _years(named.get("year")))


def _series_owner(row: dict) -> _Named:
    return _Named(_texts(row.get("title"), *_other_names(row)), _years(row.get("year")))


def _film_release(parsed: dict) -> _Named:
    info = _record(parsed.get("parsedMovieInfo"))
    return _Named(_texts(*_rows(info.get("movieTitles"))), _years(info.get("year")))


def _film_owner(row: dict) -> _Named:
    titles = _texts(row.get("title"), row.get("originalTitle"), *_other_names(row))
    return _Named(titles, _years(row.get("year"), row.get("secondaryYear")))


_KINDS = {
    radarr.MEDIUM: _Kind(
        backend=lambda: radarr.backend(), owner_field="movieId",
        command="DownloadedMoviesScan", complaint="matched to movie by ID",
        release=_film_release, owner=_film_owner, year_needed=True),
    sonarr.MEDIUM: _Kind(
        backend=lambda: sonarr.backend(), owner_field="seriesId",
        command="DownloadedEpisodesScan", complaint="matched to series by ID",
        release=_series_release, owner=_series_owner, year_needed=False),
}


def _spellings(titles: tuple[str, ...]) -> set[str]:
    """These titles as any two spellings of one share them, with and without a leading article.

    Never the empty string. A title in another script reduces to nothing, and
    nothing must not be taken for the same as nothing.
    """
    spelled = set()
    for title in titles:
        spelled.add(itunes.normalise_title(title))
        spelled.add(itunes.normalise_title(_ARTICLE.sub("", title, count=1)))
    spelled.discard("")
    return spelled


def same_title(release: _Named, owner: _Named, year_needed: bool) -> bool:
    """Whether a release is named for this film or series.

    The names have to be the same but for a leading article, case, accents
    and punctuation. A year on the release has to be one of the title's own:
    two things of one name are told apart by nothing else.
    """
    if release.years:
        if not set(release.years) & set(owner.years):
            return False
    elif year_needed:
        return False
    return bool(_spellings(release.titles) & _spellings(owner.titles))


def refused(entry: dict) -> bool:
    """Whether a queue entry is a finished download the tool would not add to the library."""
    state = str(entry.get("trackedDownloadState") or "").lower()
    health = str(entry.get("trackedDownloadStatus") or "").lower()
    # Older versions of both tools said refused this second way.
    return state == "importblocked" or (state == "importpending"
                                        and health in ("warning", "error"))


def _refused_downloads(queue: list) -> dict[str, list[dict]]:
    """The queue's refused entries, by the download client's id for their download."""
    found: dict[str, list[dict]] = {}
    for entry in queue:
        if not isinstance(entry, dict) or not refused(entry):
            continue
        download = entry.get("downloadId")
        if isinstance(download, str) and download:
            found.setdefault(download, []).append(entry)
    return found


def look(medium: str, tool: arr.Arr, queue: list, now: float | None = None) -> set[str]:
    """Finish what can be finished in one read of a tool's queue.

    Returns the downloads being imported now, by the download client's id:
    those are not refused any more, whatever their queue entry still says.
    Never raises for anything the tool does or fails to do.
    """
    kind = _KINDS.get(medium)
    if kind is None or not config.BLOCKED_IMPORT_PASS_SECONDS:
        return set()
    now = time.monotonic() if now is None else now
    downloads = _refused_downloads(queue)
    queued = [_record(entry).get("downloadId") for entry in queue]
    queued = {download for download in queued if isinstance(download, str)}
    with _guard:
        _forget(medium, tool, queued)
        return {download for download, entries in downloads.items()
                if _in_hand(_Download(kind, tool, (medium, download), entries), now)}


def _forget(medium: str, tool: arr.Arr, queued: set) -> None:
    """Drop what is remembered of this medium's downloads that have left the queue.

    Only those. One still queued keeps its verdict whatever its entry says
    now, so a download that is refused, then not, then refused again is not
    asked for a second time.
    """
    for memory in (_asked, _left, _unanswered):
        for key in [key for key in memory if key[0] == medium and key[1] not in queued]:
            if memory is _asked:
                log.info("%s: %r is out of the queue, its import done with",
                         tool.name, _asked[key].release)
            del memory[key]


def _in_hand(download: _Download, now: float) -> bool:
    """Whether this download is being imported, asking for that first where it has not been looked at."""
    if download.key in _left:
        return False
    asked = _asked.get(download.key)
    if asked is not None:
        return _still_importing(download, asked, now)
    try:
        why_not = _ask(download, now)
    except (httpx.HTTPError, ValueError) as exc:
        return _not_answered(download, exc)
    if why_not:
        _leave(download, why_not)
        return False
    return True


def _leave(download: _Download, why: str, failed: bool = False) -> None:
    """Leave a download refused, for a person, and look at it no more."""
    _left[download.key] = why
    _asked.pop(download.key, None)
    say = log.warning if failed else log.info
    say("%s: %r left for a person: %s", download.tool.name, download.release, why)


def _not_answered(download: _Download, exc: Exception) -> bool:
    """The tool did not answer a look. In hand until it has failed `_MOST_LOOKS` of them."""
    tries = _unanswered.get(download.key, 0) + 1
    _unanswered[download.key] = tries
    if tries >= _MOST_LOOKS:
        _leave(download, f"{download.tool.name} did not answer {tries} looks at it "
                         f"({type(exc).__name__})", failed=True)
        return False
    log.warning("%s did not answer about %r (%s); looked at again next time",
                download.tool.name, download.release, type(exc).__name__)
    return True


def _ask(download: _Download, now: float) -> str:
    """Ask the tool to go through a download itself, where its name vouches for it. Why not, or "" once asked."""
    if not _only_the_name(download):
        return "the tool has another complaint about it"
    owner_id = _one_owner(download)
    if owner_id is None:
        return "its queue entries do not name one film or series"
    if not download.folder:
        return "the tool does not say where it was downloaded to"
    with download.tool.client(timeout=_TIMEOUT) as client:
        if not _named_for(client, download, owner_id):
            return "its name is not the title's, leading article aside"
        answer = client.post("/command", json={
            "name": download.kind.command, "path": download.folder,
            "downloadClientId": download.key[1], "importMode": "auto"})
        answer.raise_for_status()
    _asked[download.key] = _Asked(_command_id(answer), now, download.release)
    log.info("%s: asked to import %r, refused only for its name (command %s)",
             download.tool.name, download.release, _asked[download.key].command)
    return ""


def _command_id(answer: httpx.Response) -> int | None:
    """The tool's id for a command it accepted, or None where its answer does not give one.

    Never a failure: the import is asked for either way, and asking again
    because the answer was unreadable would ask for it twice.
    """
    try:
        command = _record(answer.json()).get("id")
    except ValueError:
        return None
    return command if _whole(command) else None


def _complaints(entry: dict) -> list[str]:
    """Everything the tool says is wrong with one queue entry."""
    said = []
    for group in _rows(entry.get("statusMessages")):
        said.extend(message for message in _rows(_record(group).get("messages"))
                    if isinstance(message, str))
    return said


def _only_the_name(download: _Download) -> bool:
    """Whether the tool's one complaint about a download is how its release was named."""
    said = [message for entry in download.entries for message in _complaints(entry)]
    return bool(said) and all(download.kind.complaint in message for message in said)


def _one_owner(download: _Download) -> int | None:
    """The tool's id for the one film or series every entry of a download names."""
    owners = [entry.get(download.kind.owner_field) for entry in download.entries]
    if not all(_whole(owner) for owner in owners) or len(set(owners)) != 1:
        return None
    return owners[0]


def _named_for(client: httpx.Client, download: _Download, owner_id: int) -> bool:
    """Whether a release is named for what it was grabbed as, by the tool's own reading of its name."""
    if not download.release:
        return False
    kind = download.kind
    owner = client.get(f"/{download.tool.resource}/{owner_id}").raise_for_status().json()
    parsed = client.get("/parse", params={"title": download.release})
    parsed = parsed.raise_for_status().json()
    return same_title(kind.release(_record(parsed)), kind.owner(_record(owner)),
                      kind.year_needed)


def _still_importing(download: _Download, asked: _Asked, now: float) -> bool:
    """Whether an import asked for earlier may still be going, for a download that still reads as refused."""
    if asked.ended_at is not None:
        if now - asked.ended_at < _SETTLE_SECONDS:
            return True
        _leave(download, "the tool is done with the import and still refuses it",
               failed=True)
        return False
    if now - asked.at >= _IMPORT_LIMIT_SECONDS:
        _leave(download, "the tool has been importing it for over "
                         f"{_IMPORT_LIMIT_SECONDS // 3600} hours", failed=True)
        return False
    if asked.command is None:
        return True
    status = _command_status(download.tool, asked.command)
    if not status or status in _RUNNING:
        return True
    log.info("%s: its import of %r ended: %s", download.tool.name, download.release,
             status)
    _asked[download.key] = asked._replace(ended_at=now)
    return True


def _command_status(tool: arr.Arr, command: int) -> str:
    """Where the tool is with a command, in its own words. "" where it cannot say now: not knowing is not an ending.

    Its status, and once that is an ending, what it made of the work: a
    command that imported nothing still completes, and says "unsuccessful".
    """
    try:
        with tool.client(timeout=_TIMEOUT) as client:
            answer = client.get(f"/command/{command}")
            if answer.status_code == 404:
                return _FORGOTTEN
            said = _record(answer.raise_for_status().json())
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("%s did not say how import command %d is going (%s)",
                    tool.name, command, type(exc).__name__)
        return ""
    status = said.get("status")
    if not isinstance(status, str):
        return ""
    status = status.lower()
    result = said.get("result")
    if status in _RUNNING or not isinstance(result, str):
        return status
    return f"{status}, {result.lower()}"


def run_pass() -> int:
    """Look at each tool's queue now. How many downloads are being imported.

    For the download no list or notice is reading a queue for: a later
    episode of a series somebody already has, or anything on a server where
    nobody has notices on. A tool that cannot be read is left for the next
    pass.
    """
    in_hand = 0
    for medium, kind in _KINDS.items():
        tool = kind.backend()
        if not tool.configured:
            continue
        try:
            with tool.client(timeout=_TIMEOUT) as client:
                queue = client.get("/queue/details").raise_for_status().json()
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("%s queue not read (%s); refused downloads are looked at "
                        "next pass", tool.name, type(exc).__name__)
            continue
        in_hand += len(look(medium, tool, _rows(queue)))
    return in_hand


def watch() -> None:
    """Start looking at the queues on a schedule, where this is on."""
    if not config.BLOCKED_IMPORT_PASS_SECONDS:
        log.info("refused imports: left to the tools, none finished here")
        return
    # Through a lambda, so a pass is whatever `run_pass` is when it is made.
    passes.every(passes.Pass(lambda: run_pass(), config.BLOCKED_IMPORT_PASS_SECONDS,
                             "blocked-imports", "refused imports", log))
    log.info("refused imports: queues looked at every %d s",
             config.BLOCKED_IMPORT_PASS_SECONDS)
