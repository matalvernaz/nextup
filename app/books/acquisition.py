"""Optional acquisition explanations, without slowing library or request reads.

What Listenarr is doing about each waiting book, as a phase (`phases`) and the
sentence its list row shows: downloading, stuck, being added, refused, failed,
or nothing usable found yet. The list reads a snapshot refreshed behind it;
the trouble notices read one of their own, now (`assess_now`).
"""
import json
import threading
import time

import httpx

from .. import config, listenarr, logs, phases

log = logs.get("books.acquisition")

# One safe snapshot serves every account. Network work never holds the cache lock.
_cache: tuple[str, float, dict[str, str]] | None = None
_guard = threading.Lock()
_refreshing: threading.Thread | None = None
_CACHE_SECONDS = 60
_FAILURE_SECONDS = 15
_BUDGET_SECONDS = 5
_MAX_BYTES = 16 * 1024 * 1024
_TIMEOUT = httpx.Timeout(1, connect=1)


def enrich(rows: list[dict], *, key: str = "asin") -> list[dict]:
    """Opt in only where a response actually displays acquisition explanations."""
    pending = {row[key] for row in rows
               if row.get("medium", "book") == "book" and row.get(key)
               and row.get("state") in ("on_its_way", "still_looking")}
    explanations = details(pending)
    return [{**row, "detail": explanations[row[key]]}
            if row.get(key) in explanations
            and row.get("medium", "book") == "book"
            and row.get("state") in ("on_its_way", "still_looking")
            else row for row in rows]


def details(asins: set[str]) -> dict[str, str]:
    """Return cached details immediately, even on a cold cache or during an outage."""
    if not asins or not listenarr.configured():
        return {}
    warm()
    with _guard:
        snapshot = _cache[2] if _cache and _cache[0] == config.LISTENARR_URL else {}
        return {asin: snapshot[asin] for asin in asins if asin in snapshot}


def warm() -> threading.Thread | None:
    """Start at most one refresh; callers never wait for Listenarr to answer."""
    global _refreshing
    if not listenarr.configured():
        return None
    address = config.LISTENARR_URL
    with _guard:
        if _refreshing is not None:
            return _refreshing
        if _cache and _cache[0] == address and time.monotonic() < _cache[1]:
            return None
        worker = threading.Thread(target=_refresh, args=(address,),
                                  name="book-acquisition-details", daemon=True)
        _refreshing = worker
        worker.start()
        return worker


def _client(address: str) -> httpx.Client:
    return httpx.Client(base_url=address, timeout=_TIMEOUT)


def _read(client: httpx.Client, path: str, deadline: float):
    # A read timeout only bounds inactivity. Check the shared deadline between raw
    # chunks too, so a backend trickling bytes cannot occupy this worker forever.
    body = bytearray()
    with client.stream("GET", path, headers={"Accept-Encoding": "identity"}) as response:
        response.raise_for_status()
        for chunk in response.iter_raw():
            if time.monotonic() >= deadline or len(body) + len(chunk) > _MAX_BYTES:
                raise ValueError("acquisition snapshot exceeded its read budget")
            body.extend(chunk)
    if time.monotonic() >= deadline:
        raise ValueError("acquisition snapshot exceeded its read budget")
    return json.loads(body)


def assess_now() -> dict[str, phases.Assessment] | None:
    """Every book's phase by ASIN, read from Listenarr now; None when it cannot say.

    For the trouble notices, which run on a thread of their own and want the
    answer as it is rather than the list's last minute's. What it reads
    refreshes the list's explanations on the way past.
    """
    global _cache
    if not listenarr.configured():
        return None
    address = config.LISTENARR_URL
    try:
        assessments = _snapshot(address)
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        log.warning("acquisition phases unavailable (%s)", type(exc).__name__)
        return None
    with _guard:
        if config.LISTENARR_URL == address:
            _cache = (address, time.monotonic() + _CACHE_SECONDS,
                      _sentences(assessments))
    return assessments


def _snapshot(address: str) -> dict[str, phases.Assessment]:
    deadline = time.monotonic() + _BUDGET_SECONDS
    with _client(address) as client:
        books = _read(client, "/api/v1/library", deadline)
        downloads = _read(client, "/api/v1/downloads", deadline)
    if not isinstance(books, list) or not isinstance(downloads, list):
        raise ValueError("unreadable acquisition snapshot")
    latest = _latest(downloads)
    # How far each download still coming down has got, so a stuck one can be
    # told from a slow one.
    amounts = {}
    for download in latest.values():
        amount = _amount(download)
        if download.get("status") in _IN_FLIGHT and amount is not None:
            amounts[_download_key(download)] = amount
    now = time.time()
    unmoved = phases.unmoved_since(amounts, now)
    return _assess(books, latest, unmoved, now)


def _refresh(address: str) -> None:
    global _cache, _refreshing
    snapshot = {}
    lifetime = _FAILURE_SECONDS
    try:
        snapshot = _sentences(_snapshot(address))
        lifetime = _CACHE_SECONDS
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        log.warning("acquisition details unavailable (%s); request states are unchanged", type(exc).__name__)
    finally:
        with _guard:
            if config.LISTENARR_URL == address:
                _cache = (address, time.monotonic() + lifetime, snapshot)
            _refreshing = None


#: Listenarr's download states for a copy still on its way down. Paused and
#: queued ones are included: standing still for hours is standing still,
#: whatever the reason, and is what the asker would want to know.
_IN_FLIGHT = ("Queued", "Downloading", "Paused")
#: And for a copy down and being put in place.
_BEING_ADDED = ("Completed", "Processing", "Ready", "ImportPending")


def _latest(downloads: list) -> dict[int, dict]:
    """Each book's newest download, by Listenarr's id for the book."""
    latest = {}
    for download in sorted(
            (row for row in downloads if isinstance(row, dict)),
            key=lambda row: str(row.get("startedAt") or ""), reverse=True):
        identifier = download.get("audiobookId")
        if isinstance(identifier, int):
            latest.setdefault(identifier, download)
    return latest


def _download_key(download: dict) -> str:
    identifier = download.get("id")
    if isinstance(identifier, (str, int)) and str(identifier):
        return f"listenarr:{identifier}"
    return f"listenarr:{download.get('audiobookId')}:{download.get('startedAt')}"


def _amount(download: dict) -> int | None:
    """How far a download has got, in whatever measure Listenarr gives for it."""
    size = download.get("downloadedSize")
    if isinstance(size, int) and not isinstance(size, bool):
        return size
    progress = download.get("progress")
    if isinstance(progress, (int, float)) and not isinstance(progress, bool):
        # Hundredths of a percent, so a slow download's progress is seen.
        return round(progress * 100)
    return None


def _assess(books: list, latest: dict[int, dict], unmoved: dict[str, float],
            now: float) -> dict[str, phases.Assessment]:
    """Keep safe sentences, not backend error text, paths or download credentials."""
    assessed = {}
    for book in books:
        if not isinstance(book, dict) or not isinstance(book.get("asin"), str):
            continue
        asin = book["asin"]
        release = book.get("publishedDate")
        if isinstance(release, str) and listenarr.not_yet_published(release):
            if release.startswith("2200-"):
                assessed[asin] = phases.assessed(
                    phases.NOT_RELEASED,
                    "This book has been announced without a confirmed release date.")
            else:
                assessed[asin] = phases.assessed(
                    phases.NOT_RELEASED,
                    f"Not released yet. Its release date is {release[:10]}.")
            continue
        download = latest.get(book.get("id"), {})
        status = download.get("status")
        key = _download_key(download) if download else ""
        if isinstance(book.get("fileCount"), int) and book["fileCount"] > 0:
            assessed[asin] = phases.assessed(
                phases.WAITING_FOR_LIBRARY,
                "Waiting for this book to appear in the library.")
        elif status == "ImportBlocked":
            assessed[asin] = phases.assessed(
                phases.IMPORT_BLOCKED,
                "The download finished but could not be added to the library. "
                "A keyholder needs to check this download.", key)
        elif status == "Failed":
            assessed[asin] = phases.assessed(
                phases.FAILED,
                "The download failed. This book has not reached the library.", key)
        elif status in _IN_FLIGHT:
            stuck = phases.stalled(unmoved.get(key), now)
            assessed[asin] = phases.assessed(
                phases.STALLED if stuck else phases.DOWNLOADING, download=key)
        elif status in _BEING_ADDED:
            assessed[asin] = phases.assessed(phases.IMPORTING, download=key)
        elif not download and book.get("wanted", book.get("monitored")) is True:
            assessed[asin] = phases.assessed(
                phases.NOTHING_FOUND,
                "No usable copy found yet. It is still being searched for.")
    return assessed


def _sentences(assessments: dict[str, phases.Assessment]) -> dict[str, str]:
    """What the list shows for each book: its phase's sentence, where it has one."""
    return {asin: found.sentence for asin, found in assessments.items()
            if found.sentence}
