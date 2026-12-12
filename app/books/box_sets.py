"""Offline comparison of an itemized audiobook set with individual editions.

Only for independently checked fixtures. A series listing cannot supply the
recording identities or establish that the set has no other material.
"""
from dataclasses import dataclass
import re
from unicodedata import normalize


@dataclass(frozen=True)
class Request:
    user: str
    medium: str
    asin: str
    generation: str
    state: str


@dataclass(frozen=True)
class Receipt:
    """Independent evidence of how this particular request was made."""

    user: str
    medium: str
    asin: str
    generation: str
    origin: str


@dataclass(frozen=True)
class Edition:
    asin: str
    title: str
    region: str
    authors: tuple[str, ...]
    narrators: tuple[str, ...]
    language: str
    publisher: str
    kind: str
    format: str
    released: bool
    minutes: int


@dataclass(frozen=True)
class Entry:
    """One complete recording in the set, in playback order."""

    ordinal: int
    recording: str
    asin: str
    title: str
    minutes: int
    series_number: int | None = None  # Independently verified, never inferred from ordinal.


@dataclass(frozen=True)
class Contents:
    parent: Edition
    source: str
    total: int
    entries: tuple[Entry, ...]
    complete: bool  # Verified exhaustive list of whole recordings, no other material.


@dataclass(frozen=True)
class Volume:
    recording: str
    edition: Edition


@dataclass(frozen=True)
class Observation:
    """One simulated item. The expected part count is known independently."""

    user: str
    pass_id: str
    recording: str
    asin: str
    item_id: str
    visible: bool
    playable: bool
    expected_parts: int
    parts: tuple[int, ...]
    source: str


@dataclass(frozen=True)
class Diagnosis:
    reason: str | None
    members: tuple[Volume, ...] = ()
    simulated_match: bool = False

    def report(self) -> str:
        if self.reason:
            lines = [f"Box set contents unknown. {self.reason}"]
        else:
            lines = ["Individual recordings match the supplied manifest."]
            lines.extend(f"{n}. {v.edition.title}" for n, v in enumerate(self.members, 1))
            if self.simulated_match:
                lines.append("The simulated playback checks passed.")
        lines.append("Live ownership and playability remain unknown.")
        return "\n".join(lines)


def _text(value) -> bool:
    return (type(value) is str and 0 < len(value) <= 256 and value.isprintable()
            and value == value.strip() and any(c.isalnum() for c in value)
            and value.casefold() not in {"unknown", "n/a", "none", "null"})


def _asin(value) -> bool:
    return _text(value) and re.fullmatch(r"[A-Z0-9]{10}", value) is not None


def _minutes(value) -> bool:
    return type(value) is int and 0 < value <= 100_000


def _close(a: int, b: int) -> bool:
    # Use the stricter of the two limits in versions. Duration can disprove
    # a match, but it cannot identify a recording.
    gap = abs(a - b)
    return gap <= 10 and 100 * gap <= 3 * min(a, b)


_NUMBER_LABEL = re.compile(r"\b(?:books?|volumes?|vols?\.?)[ #:]*(?=\d)", re.I)


def _label_agrees(title: str, first: int | None, count: int) -> bool:
    """A numbered title can contradict the manifest, never supply a position."""
    label = _NUMBER_LABEL.search(title)
    if not label:
        return True
    if first is None:
        return False
    # Read only a simple numeric suffix. Refuse lists, fractional positions
    # and multiple ranges instead of accepting the first plausible prefix.
    suffix = title[label.end():].rstrip(".)] ")
    if count == 1:
        return suffix == str(first)
    span = re.fullmatch(r"([0-9]{1,4})\s*(?:[-\u2010-\u2015]|to|through)\s*#?([0-9]{1,4})",
                        suffix, re.I)
    return bool(span and int(span[1]) == first and int(span[2]) == first + count - 1)


def _numbering_agrees(title: str, entries: tuple[Entry, ...]) -> bool:
    first = entries[0].series_number
    for offset, entry in enumerate(entries):
        number = entry.series_number
        if number is not None and not (type(number) is int and 1 <= number <= 9999):
            return False
        if number != (None if first is None else first + offset):
            return False
        if not _label_agrees(entry.title, number, 1):
            return False
    return _label_agrees(title, first, len(entries))


def _credits(names) -> frozenset[str]:
    if type(names) is not tuple or not 1 <= len(names) <= 32:
        return frozenset()
    normalized = set()
    for name in names:
        if not _text(name):
            return frozenset()
        name = normalize("NFC", name).casefold()
        # Allow a period after a single initial. Keep accents and surnames.
        name = re.sub(r"\b([^\W\d_])\.(?=\s|$)", r"\1", name)
        normalized.add(" ".join(name.split()))
    return frozenset(normalized) if len(normalized) == len(names) else frozenset()


def _supported(book: Edition, kind: str) -> bool:
    if not (type(book) is Edition and book.kind == kind and book.released is True
            and book.format == "unabridged narration" and _minutes(book.minutes)
            and _asin(book.asin) and _text(book.title) and _text(book.publisher)
            and _text(book.region) and _text(book.language)
            and _credits(book.authors) and _credits(book.narrators)):
        return False
    publisher = "".join(c for c in book.publisher.casefold() if c.isalnum())
    return ("graphicaudio" not in publisher and "placeholder" not in publisher
            and not re.search(r"\b(abridged|dramati[sz]ed|full[ -]cast)\b", book.title, re.I))


def _direct(request: Request, receipt: Receipt | None) -> bool:
    return (type(request) is Request and request.medium == "book"
            and request.state == "outstanding" and _asin(request.asin)
            and _text(request.user) and _text(request.generation)
            and type(receipt) is Receipt and receipt.origin == "direct"
            and receipt.medium == request.medium and receipt.asin == request.asin
            and receipt.user == request.user and receipt.generation == request.generation)


def _simulated_match(user: str, members: tuple[Volume, ...],
                     observations: tuple[Observation, ...], pass_id: str | None) -> bool:
    if not (_text(pass_id) and type(observations) is tuple and len(observations) == len(members)):
        return False
    expected = {v.recording: v.edition.asin for v in members}
    items = set()
    for row in observations:
        if not (type(row) is Observation and row.source == "requester"
                and row.user == user and row.pass_id == pass_id
                and row.visible is True and row.playable is True
                and _text(row.item_id) and row.item_id not in items
                and _text(row.recording) and row.recording in expected
                and row.asin == expected[row.recording]
                and type(row.expected_parts) is int and 1 <= row.expected_parts <= 1000
                and type(row.parts) is tuple and len(row.parts) == row.expected_parts
                and all(type(p) is int and p == i for i, p in enumerate(row.parts, 1))):
            return False
        items.add(row.item_id)
        del expected[row.recording]
    return True


def diagnose(request: Request, receipt: Receipt | None, contents: Contents,
             candidates: tuple[Volume, ...], *, observations: tuple[Observation, ...] = (),
             pass_id: str | None = None) -> Diagnosis:
    """Compare all supplied evidence or report why no mapping can be made."""
    if not _direct(request, receipt):
        return Diagnosis("No matching proof of a direct, outstanding book request.")
    if not (type(contents) is Contents and contents.source == "publisher manifest"
            and contents.complete is True and type(contents.total) is int
            and 2 <= contents.total <= 20 and type(contents.entries) is tuple
            and len(contents.entries) == contents.total):
        return Diagnosis("A complete itemized publisher manifest is required.")
    parent = contents.parent
    if not _supported(parent, "box set") or parent.asin != request.asin:
        return Diagnosis("The requested edition is unconfirmed or unsupported.")
    if type(candidates) is not tuple or len(candidates) != contents.total:
        return Diagnosis("Missing or extra individual editions.")

    by_recording = {}
    asins = {parent.asin}
    for volume in candidates:
        if not (type(volume) is Volume and _text(volume.recording)
                and _supported(volume.edition, "book")):
            return Diagnosis("An individual recording is unconfirmed or unsupported.")
        book = volume.edition
        if book.asin in asins or volume.recording in by_recording:
            return Diagnosis("Repeated edition or competing recording.")
        if (book.publisher != parent.publisher or book.region != parent.region
                or book.language != parent.language
                or _credits(book.authors) != _credits(parent.authors)
                or _credits(book.narrators) != _credits(parent.narrators)):
            return Diagnosis("The credits, publisher, region or language differ.")
        asins.add(book.asin)
        by_recording[volume.recording] = volume

    ordered = []
    for n, entry in enumerate(contents.entries, 1):
        if not (type(entry) is Entry and type(entry.ordinal) is int and entry.ordinal == n
                and _text(entry.recording) and _asin(entry.asin) and _minutes(entry.minutes)
                and _text(entry.title)):
            return Diagnosis(f"Invalid manifest entry at position {n}.")
        volume = by_recording.pop(entry.recording, None)
        if (volume is None or volume.edition.asin != entry.asin
                or volume.edition.title != entry.title
                or not _close(volume.edition.minutes, entry.minutes)):
            return Diagnosis(f"No unique matching edition at position {n}.")
        ordered.append(volume)

    if not _numbering_agrees(parent.title, contents.entries):
        return Diagnosis("The series numbering is inconsistent or unverified.")
    if not (_close(parent.minutes, sum(e.minutes for e in contents.entries))
            and _close(parent.minutes, sum(v.edition.minutes for v in ordered))):
        return Diagnosis("The combined runtime differs from the set.")
    members = tuple(ordered)
    return Diagnosis(None, members, _simulated_match(request.user, members, observations, pass_id))
