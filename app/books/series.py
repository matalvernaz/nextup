"""Filling the gaps in a series the library already holds part of.

EchoFin's series screen lists the books of one series this library has, in
reading order, and the natural question on it is "where are the others".
Listenarr can monitor a whole series, but its library is only what it has
bought, so monitoring would re-acquire every book already on the shelf -- the
architecture rule at the top of `listenarr.py` exists to stop exactly that.
This module answers the question against Jellyfin instead: which of the books
Audible files under this series are not here, and asks for only those, one at
a time, through the same path a single request takes. Every guard on that path
-- the allowance, the duplicate check, the ledger, the immediate search --
applies to each book as if it had been asked for on its own.
"""
import math
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from typing import NamedTuple

from .. import config, held, jellyfin, listenarr, logs
from .. import store as ledger
from . import audible, engine, shelves, store, wants

log = logs.get("series")


class NotASeries(LookupError):
    """Nothing in the caller's library is filed under that name."""


class Unresolvable(Exception):
    """The series is real here but cannot be matched to one Audible series."""


class Unavailable(Exception):
    """Listenarr would not answer, so nothing can be asked for."""


#: How many titles a spoken sentence names before it counts the rest.
NAMED_TITLES = 5

#: What a search row calls itself when it stands for a whole series.
SERIES_KIND = "series"

# A trailing qualifier a library adds to tell editions apart -- "(Jim Dale)",
# "(Full-Cast Editions)" -- which Audible's own series name may or may not
# carry. Tried as written first, then without it.
_QUALIFIER = re.compile(r"\s*\([^()]*\)\s*$")


def _text(value) -> str:
    """A string field out of a catalogue row, whatever actually arrived in it.

    Listenarr relays Audible's JSON as it comes, and a field that is usually a
    string is occasionally a number or null. Every field read off a row goes
    through here so a malformed row is skipped rather than raising past the
    route as a 500.
    """
    return value.strip() if isinstance(value, str) else ""


class Library(NamedTuple):
    """What a plan reads of the library: the owned index of every book, and
    the books under each series name.

    From a fresh listing, or from memory by way of `shelves.series_index`,
    which keeps both beside the index it already serves.
    """

    owned: tuple[set, dict]
    by_series: dict[str, list[dict]]

    @classmethod
    def listed(cls, books: list[dict]) -> "Library":
        return cls(engine._owned_index(books), engine._books_by_series(books))

    def members(self, name: str) -> list[dict]:
        """The books filed under `name`, by the rule a client groups by: the
        name, ignoring case and punctuation."""
        return self.by_series.get(engine._norm(name), [])


def _position(value) -> str | None:
    """A series position as a comparable string, or None when there is none.

    Jellyfin holds an integer and Audible a string that may be "3", "3.0" or
    "3.5"; comparing them as text would make book three two different books.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        return text.casefold()
    if math.isnan(number) or math.isinf(number):
        return text.casefold()
    return str(int(number)) if number == int(number) else str(number)


def _number(position: str | None) -> float | None:
    """A position `_position` gave as a number, or None for none or a span."""
    if position is None:
        return None
    try:
        number = float(position)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _span_keys(span: tuple[float, float], listed: set[float]) -> set[str]:
    """The books an omnibus collects, as `_identity` names them.

    Every whole-numbered position in the span, whether or not the listing has
    a row for it, and a half-numbered end the listing sells on its own: the
    novella at 3.5 in "1-3.5". Not a half-numbered book inside the span:
    nothing says whether "Books 1-3" holds the novella at 2.5, and counting it
    would ask for an omnibus of three books already here for a novella it most
    likely leaves out. Nor an end with no row of its own, which nothing here
    could ever answer: the library has no place for a half-numbered book, so
    only a row's title can say it is here.
    """
    books = engine.span_books(span) | {end for end in span if end in listed}
    return {_identity(_position(book), "") for book in books}


def _row_position(row: dict, series_asin: str) -> str | None:
    """The position Audible files this row at, within the series asked about.

    A book can sit in several series -- a franchise label and the numbered
    sequence -- so the membership is matched by the series' own ASIN before
    falling back to whichever one carries a number.
    """
    memberships = [m for m in (row.get("series") or []) if isinstance(m, dict)]
    for membership in memberships:
        if _text(membership.get("asin")).upper() == series_asin.upper():
            return _position(membership.get("position"))
    for membership in memberships:
        position = _position(membership.get("position"))
        if position is not None:
            return position
    return None


def _catalogue_name(rows: list, series_asin: str) -> str | None:
    """What Audible calls the series these rows belong to.

    The name a plan was asked under is the *library's* spelling, or -- from
    search -- whatever somebody typed. Neither is safe to put on a row that
    offers to acquire ten books: `_series_by_name` accepts a name whose words
    are all present rather than an exact match, so "iron druid" resolves the
    Iron Druid Chronicles and a row titled "iron druid" would not say what is
    about to be asked for. Display and identity are separated for that reason,
    and only display uses this.
    """
    for row in rows:
        if not isinstance(row, dict):
            continue
        for membership in row.get("series") or []:
            if not isinstance(membership, dict):
                continue
            if _text(membership.get("asin")).upper() != series_asin.upper():
                continue
            found = _text(membership.get("name")) or _text(membership.get("title"))
            if found:
                return found
    return None


def _not_out_yet(row: dict, today: date) -> bool:
    """A book nothing can acquire, because it has not been published.

    Measured 2026-09-05, when a nine-row listing of a four-book series turned
    five placeholders into five requests Listenarr will search for forever.

    The rule itself is `listenarr.not_yet_published`, which now also guards the
    add boundary every single request goes through. Held here as well because
    a batch counts and names what it is holding back, where the boundary can
    only refuse one book at a time.
    """
    return listenarr.not_yet_published(_text(row.get("releaseDate")), today)


def _identity(position: str | None, title: str) -> str:
    """What makes two catalogue rows one book.

    The series position where there is one -- Audible lists both marketplaces'
    editions of a book as two rows at the same position -- and the title
    otherwise, because an unnumbered companion volume is listed twice the same
    way and would be asked for twice.
    """
    if position is not None:
        return f"#{position}"
    return f"title:{engine._norm(title)}"


def _tokens(text: str) -> set[str]:
    return set(engine._norm(text).split())


#: Words that say a recording is a dramatization -- a cast, music and effects
#: in place of one reader -- as a title reads once `engine._norm` has taken the
#: punctuation out of "(Dramatized Adaptation)", "[Dramatized Adaptation]" or
#: "(Full-Cast Edition)".
DRAMATIZATION_MARKERS = ("dramatized adaptation", "dramatised adaptation", "full cast")

#: Publishers that make nothing but dramatizations, with the spaces taken out:
#: one live listing names GraphicAudio both "Graphic Audio LLC" and
#: "GraphicAudio".
DRAMATIZATION_PUBLISHERS = ("graphicaudio",)

#: Audible's content type for a performance rather than a reading. Not needed
#: to recognise GraphicAudio -- one of its rows on the same listing is an
#: ordinary "Product" -- but a dramatization from anybody else carries it.
PERFORMANCE = "performance"

#: How a cast is credited where a reader's name would be, once `_norm` has had
#: it. Audible spells it all four ways across Redwall alone ("Full Cast", "full
#: cast", "a full cast", "A Full Cast"), before the author and after.
CAST_CREDITS = frozenset({"full cast", "a full cast", "the full cast"})

#: What a book left out for being in another recording is said to be, when the
#: books left out are not all left out for the same reason.
OTHER_VERSION_REASON = "only on Audible in another version"


class Version(NamedTuple):
    """One recording of a series, as far as the catalogue says.

    Audible files every recording of a book at the same position in the
    series: the other marketplace's copy of the same reading, a re-recording
    by a new narrator, an abridgement, and GraphicAudio's dramatization. The
    first is the same book and the rest are not, and taking whichever row was
    listed first mixed them. Battle Mage Farmer came back with book 5 as the
    dramatized adaptation, because the listing put it ahead of Michael
    Kramer's reading there and nowhere else (2026-09-24); the Wheel of Time
    listing puts Rosamund Pike first at books 1, 2 and 4 and Kramer and
    Reading first at 3.

    `None` is "the catalogue did not say", and agrees with anything.
    """

    dramatized: bool | None
    abridged: bool | None
    language: str | None
    narrators: frozenset[str]


def _names_a_dramatization(text: str) -> bool:
    norm = f" {engine._norm(text)} "
    return any(f" {marker} " in norm for marker in DRAMATIZATION_MARKERS)


def _is_cast_credit(name: str) -> bool:
    """Whether a narrator credit is the cast rather than a person."""
    return engine._norm(name) in CAST_CREDITS


def _readers(names) -> frozenset[str]:
    """Who reads a recording, folded the way authors are, with the cast credit
    left out: it names nobody, so two recordings sharing it share no reader."""
    folded = {engine._norm_author(name) for name in names
              if isinstance(name, str) and not _is_cast_credit(name)}
    return frozenset(name for name in folded if name)


def _row_version(row: dict) -> Version:
    """The recording one catalogue row is.

    A cast credit among the narrators is deliberately not evidence either way.
    It is on GraphicAudio's dramatizations, and it is just as much on readings
    where a cast does the voices: Redwall's unabridged recordings by Brian
    Jacques carry it, and while it counted as a dramatization, eight of them
    were held back from a whole-series ask beside two identical ones that
    went through because Audible spelled their credit "a full cast". What does
    say is a title or subtitle that names a dramatization, a publisher that
    makes nothing else, or Audible's "Performance" type. Without any of those
    the kind is unknown, which agrees with either (see `Version`), and
    `_choose` still prefers a recording of exactly the kind wanted where a
    book has one.
    """
    names = [_text(n.get("name")) if isinstance(n, dict) else _text(n)
             for n in (row.get("narrators") or [])]
    publisher = engine._norm(_text(row.get("publisher"))).replace(" ", "")
    said = (
        _names_a_dramatization(f"{_text(row.get('title'))} {_text(row.get('subtitle'))}")
        or any(name in publisher for name in DRAMATIZATION_PUBLISHERS)
        or _text(row.get("contentType")).casefold() == PERFORMANCE)
    # A reading is a reading by default; only a cast credit with nothing else
    # to go on leaves the kind open.
    if said:
        dramatized = True
    elif any(_is_cast_credit(name) for name in names):
        dramatized = None
    else:
        dramatized = False
    book_format = _text(row.get("bookFormat")).casefold()
    abridged = {"abridged": True, "unabridged": False}.get(book_format)
    return Version(dramatized, abridged, _text(row.get("language")).casefold() or None,
                   _readers(names))


def _member_version(book: dict, by_asin: dict[str, Version],
                    at_key: dict[str, list[Version]]) -> Version | None:
    """Which recording a book in the library is, or None when nothing says.

    Its Audible id decides where the listing carries it. Failing that, its
    reader: the recording at the same position that one of its narrators
    reads. Failing both, what its own name says, which is enough to tell a
    dramatization from a reading and no more. A cast among its narrators says
    nothing here either, for the reason given on `_row_version`.
    """
    asin = (engine._asin(book) or "").upper()
    if asin in by_asin:
        return by_asin[asin]
    names = engine._people(book, "Narrator")
    readers = _readers(names)
    position = _position(book.get("IndexNumber"))
    if readers and position is not None:
        for version in at_key.get(_identity(position, ""), ()):
            if version.narrators & readers:
                return version
    if _names_a_dramatization(book.get("Name") or ""):
        return Version(True, None, None, readers)
    return Version(None, None, None, readers) if readers else None


def _prevailing(values, prefer=None):
    """The value most of `values` share, ignoring None; `prefer` wins a tie."""
    counted = Counter(value for value in values if value is not None)
    if not counted:
        return None
    top = max(counted.values())
    leaders = [value for value, count in counted.items() if count == top]
    return prefer if prefer in leaders else leaders[0]


def _compatible(version: Version, wanted: Version) -> bool:
    """Whether a recording is the kind asked for: read or dramatized, abridged
    or not, in the same language. A side the catalogue left blank agrees with
    anything. A different reader is not a different kind -- a series recast
    halfway through has only the one recording of its later books."""
    pairs = ((version.dramatized, wanted.dramatized),
             (version.abridged, wanted.abridged),
             (version.language, wanted.language))
    return all(mine is None or theirs is None or mine == theirs for mine, theirs in pairs)


def _wanted_version(members: list[dict], candidates: list[dict]) -> Version:
    """The recording a plan asks for.

    What the library already holds of the series decides, by the majority of
    the books it can place, and its readers are the ones to prefer. What that
    leaves open is settled by the listing: a narrated reading over a
    dramatization wherever Audible has one, unabridged over abridged, and
    otherwise the kind that covers the most of the series. Narrated first
    rather than most-covered first because what this asks for lands in the
    ordinary book library, and dramatizations are a collection of their own
    here, kept apart so the two recordings of one book never collide. Anybody
    who does hold dramatizations of the series in that library is asked for
    more of them, by the first rule.
    """
    by_asin = {c["asin"]: c["version"] for c in candidates}
    at_key: dict[str, list[Version]] = {}
    for candidate in candidates:
        at_key.setdefault(candidate["key"], []).append(candidate["version"])
    held = [version for version in (_member_version(book, by_asin, at_key)
                                    for book in members) if version is not None]
    wanted = Version(
        _prevailing((v.dramatized for v in held), prefer=False),
        _prevailing((v.abridged for v in held), prefer=False),
        _prevailing(v.language for v in held),
        frozenset().union(*(v.narrators for v in held)))
    covered: dict[tuple, set[str]] = {}
    for candidate in candidates:
        version = candidate["version"]
        if not candidate["notOut"] and _compatible(version, wanted):
            kind = (version.dramatized, version.abridged, version.language)
            covered.setdefault(kind, set()).add(candidate["key"])
    if not covered:
        return wanted
    dramatized, abridged, language = max(
        covered, key=lambda kind: (kind[0] is False, kind[1] is not True, len(covered[kind])))
    return Version(
        wanted.dramatized if wanted.dramatized is not None else dramatized,
        wanted.abridged if wanted.abridged is not None else abridged,
        wanted.language if wanted.language is not None else language,
        wanted.narrators)


def _reader_coverage(candidates: list[dict], wanted: Version) -> Counter:
    """How many books of the series each reader of the wanted kind reads."""
    read: dict[str, set[str]] = {}
    for candidate in candidates:
        if candidate["notOut"] or not _compatible(candidate["version"], wanted):
            continue
        for name in candidate["version"].narrators:
            read.setdefault(name, set()).add(candidate["key"])
    return Counter({name: len(keys) for name, keys in read.items()})


def _choose(editions: list[dict], wanted: Version, coverage: Counter) -> dict | None:
    """The row to ask for, out of every listing of one missing book.

    Only a recording of the kind wanted, and of those the one with a reader
    the library already has, then one of exactly the kind wanted over one
    that only agrees with it because the catalogue is silent, then the one
    whose reader reads most of the series -- so a series nobody holds any of
    stays in one voice where the catalogue offers a choice. Then the first
    listed, as before: the two marketplaces' copies of one reading are the
    same recording. None when the book is only listed in another kind.

    The exact-kind step comes before the reader count on purpose. A cast the
    catalogue says nothing about agrees with a reading, and a radio drama
    performs every book of its series with the same named cast, so on reader
    count alone it would take the whole series from readers who each read one
    book. Where the drama is the only recording of a book, it is still asked
    for: there is nothing exact to prefer.
    """
    # Never a GraphicAudio dramatization where this server gets those from
    # GraphicAudio itself (REFUSE_GRAPHIC_AUDIO); with only that listed, the
    # book is left for GraphicAudio. Imported here: versions reads this module.
    from . import versions
    eligible = [c for c in editions
                if _compatible(c["version"], wanted) and not versions.refuses(c)]
    if not eligible:
        return None

    def preference(candidate: dict) -> tuple[int, int, int]:
        version = candidate["version"]
        readers = version.narrators
        same_kind = version.dramatized == wanted.dramatized
        return (len(readers & wanted.narrators),
                1 if same_kind else 0,
                max((coverage[name] for name in readers), default=0))

    # `max` keeps the first of equals, which is the listing's order.
    return max(eligible, key=preference)


def _other_version_reason(version: Version, wanted: Version) -> str:
    """Why a book listed only as `version` was not asked for, spoken."""
    if version.dramatized and wanted.dramatized is False:
        return "only on Audible as a dramatized adaptation"
    if version.dramatized is False and wanted.dramatized:
        return "not on Audible as a dramatized adaptation"
    if version.abridged and wanted.abridged is False:
        return "only on Audible abridged"
    if version.abridged is False and wanted.abridged:
        return "only on Audible unabridged"
    if version.language and wanted.language and version.language != wanted.language:
        return f"not on Audible in {wanted.language.capitalize()}"
    return OTHER_VERSION_REASON


def _series_from_members(members: list[dict], name: str) -> tuple[str, str] | None:
    """The Audible series behind these books, from one that carries an ASIN.

    The membership whose name is the library's spelling wins; failing that,
    the one that matches once a trailing qualifier is dropped; failing that,
    the numbered series the book primarily belongs to, on the grounds that a
    book on this screen is in this series whatever Audible calls it. Returns
    (series ASIN, marketplace it was found in).
    """
    wanted = engine._norm(name)
    unqualified = engine._norm(_QUALIFIER.sub("", name))
    best: tuple[int, str, str] | None = None
    for book in members:
        # Folded, as every ASIN here is: the product cache is keyed by what it
        # was asked for, and Jellyfin hands back whatever spelling it was given.
        asin = (engine._asin(book) or "").upper()
        if not asin:
            continue
        product = audible.product(asin)
        if not product:
            continue
        region = product.get("_region") or config.AUDIBLE_REGION
        primary_name, _ = audible._primary_series(product)
        primary = engine._norm(primary_name or "")
        for membership in product.get("series") or []:
            if not isinstance(membership, dict):
                continue
            series_asin = _text(membership.get("asin")).upper()
            if not series_asin:
                continue
            title = engine._norm(
                _text(membership.get("title")) or _text(membership.get("name")))
            if not title:
                continue
            if title == wanted:
                rank = 0
            elif title == unqualified:
                rank = 1
            elif title == primary:
                rank = 2
            else:
                continue
            if best is None or rank < best[0]:
                best = (rank, series_asin, region)
        if best is not None and best[0] == 0:
            break
    if best is None:
        return None
    return best[1], best[2]


def _series_by_name(name: str) -> tuple[tuple[str, str] | None, int]:
    """Audible's own series search, trusted only when it is unambiguous.

    The fallback for a series none of whose books carries an Audible id --
    the torrented half of a library. Three readings of the name are tried in
    turn, each accepted only when exactly one series answers to it: the name
    as the library spells it; a series whose name contains every word of it,
    which is how "Harry Potter (Stephen Fry)" finds "Harry Potter (Narrated by
    Stephen Fry)" and "Wheel of Time" finds "The Wheel of Time"; and the name
    with its trailing qualifier dropped. Two matches at any step is a guess
    about which edition somebody meant, and a guess here acquires the wrong
    narrator's books, so it refuses rather than trying a looser reading.

    Answers with the resolution *and* how many series answered to the name at
    all, because those are two different failures and the caller owes a
    different sentence for each: a name nothing in the catalogue carries is not
    a series, while one carried by three is a series this cannot pick an
    edition of. They were the same `None` while the only caller had a library
    book behind the name to fall back on describing.
    """
    matches, listed = _readings(name)
    if len(matches) == 1:
        asin, row = matches[0]
        return (asin, _text(row.get("region")) or config.AUDIBLE_REGION), listed
    if len(matches) > 1:
        log.info("series name %r matches %d Audible series; refusing to guess",
                 name.strip(), len(matches))
    return None, listed


def _readings(name: str) -> tuple[list[tuple[str, dict]], int]:
    """The catalogue series a name answers to, at the first reading that finds
    any, and how many series the searches returned at all.

    The readings `_series_by_name` describes. Kept apart from it because two
    callers want different things from the same answer: one series to plan,
    or every series a listener could have meant, to choose between.
    """
    full = name.strip()
    unqualified = _QUALIFIER.sub("", name).strip()
    rows_by_asin: dict[str, dict] = {}
    for query in dict.fromkeys([full, unqualified]):
        if not query:
            continue
        rows = listenarr.series_candidates(query)
        if rows is None:
            raise Unavailable("Listenarr did not answer.")
        for row in rows:
            asin = _text(row.get("asin")).upper()
            if asin and asin not in rows_by_asin:
                rows_by_asin[asin] = row
    if not rows_by_asin:
        return [], 0

    wanted = engine._norm(full)
    wanted_tokens = _tokens(full)
    rules = [
        lambda listed: listed == wanted,
        lambda listed: bool(wanted_tokens) and wanted_tokens <= set(listed.split()),
        lambda listed: bool(unqualified) and listed == engine._norm(unqualified),
    ]
    for rule in rules:
        matches = [(asin, row) for asin, row in rows_by_asin.items()
                   if rule(engine._norm(_text(row.get("name"))))]
        if matches:
            return matches, len(rows_by_asin)
    return [], len(rows_by_asin)


#: How many series one searched name may offer to choose between. Each is a
#: plan, which is two catalogue requests, and a client gives the whole search
#: twenty seconds, so the list stays short and is planned a few at a time.
MAX_CHOICES = 6
CHOICE_WORKERS = 4


def plans_for(user: jellyfin.User, query: str) -> list[dict]:
    """A plan for every series a searched name could mean.

    One plan when the name picks out one series. When several answer to it,
    one plan for each, up to `MAX_CHOICES`, so a listener chooses rather than
    being told there is no such series: "disney" is a word in two of
    Audible's, and searching for it said "No series found" (2026-09-24).
    `plan` still refuses to guess for anybody who asks it for one series; each
    choice is planned under the catalogue's own name for it, which picks that
    series and no other, and asking for it re-plans under the same name.

    Empty when nothing answers. Raises `Unavailable` when Listenarr will not.
    Planned against the library as `shelves.series_index` keeps it in memory,
    at most `OWNED_TTL_SECONDS` old, the age a book search already accepts:
    listing it afresh is eleven seconds of the twenty the client gives a
    search. What asking does is planned against a fresh listing.
    """
    query = query.strip()
    if not query:
        return []
    library = Library(*shelves.series_index(user))
    try:
        return [plan(user, query, library=library)]
    except NotASeries:
        return []
    except Unresolvable:
        pass
    matches, _ = _readings(query)
    names: list[str] = []
    seen: set[str] = set()
    for _asin, row in matches:
        name = _text(row.get("name"))
        key = engine._norm(name)
        if key and key not in seen:
            seen.add(key)
            names.append(name)
    names = names[:MAX_CHOICES]
    if not names:
        return []

    def choice(name: str) -> dict | None:
        try:
            return plan(user, name, library=library)
        except (NotASeries, Unresolvable) as exc:
            # Two catalogue series under one name cannot be told apart by it,
            # and a choice that cannot be asked for is not one to offer.
            log.info("series choice %r for %r not offered: %s", name, query, exc)
            return None

    # A few at a time: each plan waits on the catalogue, not on this process.
    with ThreadPoolExecutor(max_workers=CHOICE_WORKERS) as pool:
        planned = list(pool.map(choice, names))
    return [found for found in planned if found is not None]


def _named_in(title: str, index) -> bool:
    """Whether a listing's title names a book in `index`, under any of the
    forms `engine._title_keys` gives it, a shared prefix alone excepted.

    Within one series a title is evidence enough without an author; the
    library's copy can carry a shorter title than Audible's under an author
    tag padded with the series name.
    """
    return any(key in index and not engine.shares_only_a_prefix(key, title, index)
               for key in engine._title_keys(title))


def plan(user: jellyfin.User, name: str, anchor_item_id: str | None = None,
         library: Library | None = None) -> dict:
    """What asking for the rest of a series would do, decided without doing it.

    Owned is judged three ways, and the third is the one that matters: by
    ASIN, by title and author as everywhere else, and by *position*. Audible
    files both marketplaces' editions of one book at the same position --
    the Philosopher's and the Sorcerer's Stone are two rows, both book one --
    so without the position rule a library holding every book of the series
    would be asked to acquire all of them again under their other titles.

    "On order" is an unfulfilled request from anybody in the household, and
    nothing else. A book this listener hid on the Discover shelf is left out
    and said to be, not folded in with the ones on their way. A book Audible
    has not published is held back the same way -- see `_not_out_yet`.

    **A series the library holds none of is a valid plan, not an error.** It
    used to be refused, because the only caller was the series screen, which
    can only be reached through a book already here. Search is the second
    caller and asks the opposite question -- "get me this whole series" --
    and answering it is the difference between acquiring a series in one tap
    and acquiring book one, waiting for it to import, and then asking again
    from a screen that has only now appeared. With no members, `_series_by_name`
    resolves it from the catalogue alone, which is the same fallback a series
    whose books carry no Audible id already relies on, and every row comes back
    as a gap. An *anchored* plan still requires its anchor: that caller names a
    book on screen and a name that does not hold it is a mismatch worth
    refusing.

    **Every gap is asked for in one recording** -- see `Version`. A book
    Audible lists only as another recording is neither owned nor missing: it
    is `otherVersion`, held back and said to be, as a book that is not out
    is.

    The library is listed afresh unless `library` is given. Search gives the
    one kept in memory; asking, from the series screen or from search, does
    not, because what it decides is acted on.
    """
    name = name.strip()
    if not name:
        raise NotASeries("Enter the name of a series.")
    if library is None:
        library = Library.listed(jellyfin.books(user.id))
    members = library.members(name)
    if anchor_item_id and all(book.get("Id") != anchor_item_id for book in members):
        raise NotASeries(f"That book is not filed under {name} in your library.")

    resolved = _series_from_members(members, name)
    listed = 0
    if resolved is None:
        resolved, listed = _series_by_name(name)
    if resolved is None:
        if not members and not listed:
            # Nothing here is filed under it and the catalogue has never heard
            # of it either. That is not a series at all, which is a different
            # answer from one that exists and cannot be pinned to an edition --
            # and the caller shows a row for the second and none for the first.
            raise NotASeries(
                f"Neither your library nor Audible has a series called {name}.")
        raise Unresolvable(
            f"Could not tell which Audible series {name} is. "
            + ("The name alone is not enough to pick an edition."
               if not members else
               "None of these books carries an Audible id that names one, and "
               "the name alone is not enough to pick an edition."))
    series_asin, region = resolved

    rows = listenarr.series_books(series_asin, region)
    if rows is None:
        raise Unavailable("Listenarr did not answer.")
    if not rows:
        raise Unresolvable(f"Audible lists no books under {name}.")

    asins, by_title = library.owned
    # Folded to upper case, as the catalogue rows are below. Jellyfin and the
    # ledger keep whatever spelling they were handed.
    asins = {a.upper() for a in asins if isinstance(a, str)}
    # Within one series a title alone is evidence. The library's own copy can
    # carry a shorter title than Audible's listing -- "Side Jobs" against
    # "Side Jobs: Stories from the Dresden Files" -- under an author tag padded
    # with the series name, which the household-wide check rightly refuses to
    # take for the same author. Measured on the live library, 2026-09-02.
    # As an index rather than a bare set of keys, so a prefix several books
    # share is not taken for one of them: "Disney Princess: Moana and Tales
    # from Motunui" read as held because "Disney Princess: Belle..." is
    # (2026-09-24). See `engine.shares_only_a_prefix`.
    _, member_titles = engine._owned_index(members)
    ordered = {a.upper() for a in store.ordered_asins()}
    # By title too. This listing can come from the other marketplace, whose
    # ASINs differ from the ones the books were asked for under, and on ASIN
    # alone three Disney books already on order read as gaps to ask for again.
    _, ordered_titles = engine._owned_index(
        [{"Name": title} for title in store.ordered_titles()])
    hidden = {a.upper() for a in store.dismissed_asins(user.key)}
    today = datetime.now(timezone.utc).date()

    # Two passes. A row is judged on its own first -- owned by id or by title
    # and author, on order, or hidden -- and only then by what it shares an
    # identity with, because the two editions of one book can arrive in either
    # order and the second must not be planned for as a gap when the first
    # turns out to be owned.
    owned_keys = {
        _identity(position, "") for book in members
        if (position := _position(book.get("IndexNumber"))) is not None
    }
    candidates: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        asin = _text(row.get("asin")).upper()
        if not asin or asin in seen:
            continue
        seen.add(asin)
        title = _text(row.get("title"))
        if not title:
            # Nothing to recognise it by and nothing to ask for it under.
            log.info("series row %s has no title; skipped", asin)
            continue
        position = _row_position(row, series_asin)
        candidate = {
            "asin": asin,
            "title": title,
            "authors": [_text(a.get("name")) for a in (row.get("authors") or [])
                        if isinstance(a, dict) and _text(a.get("name"))],
            "position": position,
            "key": _identity(position, title),
            "version": _row_version(row),
        }
        candidate["owned"] = (engine._already_owned(candidate, asins, by_title)
                              or _named_in(title, member_titles))
        # Ahead of "on order", because a placeholder asked for in an earlier
        # tap is not on its way and saying so would be a lie with a search
        # behind it.
        candidate["notOut"] = not candidate["owned"] and _not_out_yet(row, today)
        candidate["ordered"] = (not candidate["owned"] and not candidate["notOut"]
                                and (asin in ordered or _named_in(title, ordered_titles)))
        candidate["hidden"] = (not candidate["owned"] and not candidate["notOut"]
                               and not candidate["ordered"] and asin in hidden)
        if candidate["owned"]:
            owned_keys.add(candidate["key"])
        candidates.append(candidate)
    # An omnibus is filed at a span of the series ("1-3") and is not a book of
    # its own: it is the books it collects. Read as text, the span was a key no
    # book matched, so "Ether Collapse Omnibus, Books 1-3" was asked for as the
    # only gap in a series whose books 1 to 5 were all here (2026-12-03).
    listed = {number for c in candidates
              if (number := _number(c["position"])) is not None}
    spans = {c["key"]: _span_keys(span, listed) for c in candidates
             if (span := engine.series_span(c["position"])) is not None}
    # Holding the omnibus is holding each of its books, so none of them is a
    # gap to ask for again one at a time.
    for candidate in candidates:
        if candidate["key"] in spans and (candidate["owned"] or candidate["key"] in owned_keys):
            owned_keys |= spans[candidate["key"]]
    ordered_keys = {c["key"] for c in candidates if c["ordered"]}
    # An omnibus already on its way brings the books it collects, so none of
    # them is a gap to ask for one at a time either. Not where every one of
    # them is here: then the order is the redundant thing.
    for candidate in candidates:
        books = spans.get(candidate["key"])
        if books is not None and candidate["key"] in ordered_keys and not books <= owned_keys:
            ordered_keys |= books - owned_keys
    hidden_keys = {c["key"] for c in candidates if c["hidden"]}
    # One recording for the whole series. Decided before any gap is filled,
    # because it is the library's copies that say which one this is.
    wanted = _wanted_version(members, candidates)
    coverage = _reader_coverage(candidates, wanted)

    have: list[dict] = []
    not_out: list[dict] = []
    on_order: list[dict] = []
    left_out: list[dict] = []
    # Every listing of each missing book, in the order Audible lists them,
    # chosen between once they are all in hand.
    gaps: dict[str, list[dict]] = {}
    # Each omnibus waits until every book it collects has its answer.
    omnibuses: list[dict] = []
    for candidate in candidates:
        key = candidate["key"]
        if key in spans:
            omnibuses.append(candidate)
        elif candidate["owned"] or key in owned_keys:
            if not any(row["key"] == key for row in have):
                have.append(candidate)
        elif candidate["notOut"]:
            # On the row's own date and no other row's. One marketplace can
            # list a book as out while the other still shows a placeholder for
            # it, and the edition that is out is a real gap. A placeholder for
            # another recording says nothing about this one.
            if _compatible(candidate["version"], wanted):
                not_out.append(candidate)
        elif candidate["ordered"] or key in ordered_keys:
            if not any(row["key"] == key for row in on_order):
                on_order.append(candidate)
        elif candidate["hidden"] or key in hidden_keys:
            left_out.append(candidate)
        else:
            gaps.setdefault(key, []).append(candidate)

    not_out_keys = {c["key"] for c in not_out}
    missing: list[dict] = []
    other_version: list[dict] = []
    for key, editions in gaps.items():
        chosen = _choose(editions, wanted, coverage)
        if chosen is not None:
            # One book, one request, in the recording the series is in.
            missing.append(chosen)
        elif key not in not_out_keys:
            # Listed only as another recording -- the dramatization of a
            # series read by one narrator, or the reading of one somebody
            # holds as a dramatization. Not asked for, and said so. A book
            # whose own recording is announced is not out yet instead.
            other_version.append(editions[0])
    # Now each omnibus. One is asked for only where it is the one way to get a
    # book it collects: where every book in it is here, on its way, being asked
    # for one at a time, hidden, or announced on its own, it would only acquire
    # some of them twice. Matt (2026-12-03): not when he already has every book
    # it would cover. Those are `covered`, which nothing asks for or counts as
    # a book. Here is the library's word as well as the listing's: a book the
    # library holds at a place Audible has no row for is still here. And on
    # its way is every book an omnibus on order brings, listed alone or not.
    answered = (owned_keys | ordered_keys
                | {c["key"] for c in on_order + missing + left_out + not_out})
    covered: list[dict] = []
    omnibus_gaps: dict[str, list[dict]] = {}
    for candidate in omnibuses:
        key = candidate["key"]
        books = spans[key]
        if candidate["owned"] or key in owned_keys:
            # Held, and counted as the books it collects (`_distinct_books`),
            # whether or not Audible also lists them one at a time.
            candidate["collects"] = sorted(books)
            if not any(row["key"] == key for row in have):
                have.append(candidate)
        elif books <= owned_keys:
            # Every book in it is here, so an order for it is the redundant
            # thing and is not reported as on its way.
            covered.append(candidate)
        elif candidate["ordered"] or key in ordered_keys:
            # On its way, counted as the books it brings that are not here.
            candidate["collects"] = sorted(books - owned_keys)
            if not any(row["key"] == key for row in on_order):
                on_order.append(candidate)
        elif books <= answered:
            covered.append(candidate)
        elif candidate["notOut"]:
            if _compatible(candidate["version"], wanted):
                not_out.append(candidate)
        elif candidate["hidden"] or key in hidden_keys:
            left_out.append(candidate)
        else:
            omnibus_gaps.setdefault(key, []).append(candidate)
    not_out_keys = {c["key"] for c in not_out}
    answered_before_picks = set(answered)
    picked: dict[str, dict] = {}
    pending = dict(omnibus_gaps)
    while pending:
        # Two omnibuses can bring the same book, and one is enough. The one
        # bringing the most books nothing else answers goes first, and one
        # that then brings none is not asked for: only one of "1-3" and "2-4"
        # around a book 3 sold only inside them, and "1-6" alone where books 3
        # and 6 are. A book Audible also sells alone is still asked for alone,
        # even inside an omnibus asked for: one book on its own is far likelier
        # to be found than an omnibus, and the omnibus is asked for only for
        # the book sold nowhere else.
        key = max(pending, key=lambda span_key: len(spans[span_key] - answered))
        editions = pending.pop(key)
        if spans[key] <= answered:
            covered.extend(editions)
            continue
        chosen = _choose(editions, wanted, coverage)
        if chosen is not None:
            picked[key] = chosen
            answered |= spans[key]
        elif key not in not_out_keys:
            other_version.append(editions[0])
    # A later pick can make an earlier one redundant: "3-7" first, for the
    # five books it brings, then "1-4" and "5-8", which bring all eight
    # between them. Each pick the others already answer is dropped.
    for key in list(picked):
        answered_by_others = set(answered_before_picks)
        for other in picked:
            if other != key:
                answered_by_others |= spans[other]
        if spans[key] <= answered_by_others:
            covered.extend(omnibus_gaps[key])
            del picked[key]
    missing.extend(picked.values())
    # Nor is a book being asked for, or already on its way, also one that is
    # not out yet because the other marketplace still shows a placeholder for
    # it. One book, one answer.
    settled_keys = {c["key"] for c in missing + on_order}
    not_out = [c for c in not_out if c["key"] not in settled_keys]
    reasons = {_other_version_reason(c["version"], wanted) for c in other_version}
    other_reason = reasons.pop() if len(reasons) == 1 else OTHER_VERSION_REASON

    log.info("series plan user=%s series=%r asin=%s region=%s listed=%d have=%d "
             "on_order=%d hidden=%d not_out=%d missing=%d other_version=%d "
             "covered=%d dramatized=%s abridged=%s language=%s readers=%s",
             user.key, name, series_asin, region, len(seen), len(have),
             len(on_order), len(left_out), len(not_out), len(missing),
             len(other_version), len(covered), wanted.dramatized,
             wanted.abridged, wanted.language,
             ",".join(sorted(wanted.narrators)) or "-")
    return {
        "series": name,
        # Identity stays `series` -- it is what re-plans to this same answer,
        # and what the anchored caller and the ledger already use. This is the
        # name to *show*, which is not always the same string.
        "catalogueName": _catalogue_name(rows, series_asin) or name,
        "seriesAsin": series_asin,
        "region": region,
        "have": have,
        "onOrder": on_order,
        "leftOut": left_out,
        "notOut": not_out,
        "missing": missing,
        "otherVersion": other_version,
        "otherVersionReason": other_reason,
        # An omnibus of books accounted for one at a time. Never asked for.
        "covered": covered,
        "rows": {_text(row.get("asin")).upper(): row
                 for row in rows if isinstance(row, dict)},
    }


def state_sentence(have: int, on_order: int, missing: int, other_version: int = 0,
                   other_reason: str = OTHER_VERSION_REASON) -> str:
    """What a row says about a series, before anybody asks for it.

    Deliberately not `sentence`, which describes what one tap just did and
    reads as a past tense. This describes the state a person is choosing from.

    Owning none of it is an ordinary answer rather than a refusal, so the counts
    have to read as a sentence at zero too: "0 of 12 in your library" is
    arithmetic where "none of the 12" is English, and it is spoken aloud.

    Books listed only as another recording count towards the total and are
    named as such, so a series with nothing left to ask for is not claimed
    to be all here.

    Lives here rather than in one adapter because both search routes put the
    same row on screen and a second copy is a second wording to drift.
    """
    if other_version:
        total = have + on_order + missing + other_version
        parts = [f"{have} of {total} in your library" if have
                 else f"None of the {total} in your library"]
        if on_order:
            parts.append(f"{on_order} already on order")
        parts.append(f"{other_version} {other_reason}")
        if missing:
            parts.append(f"{missing} to ask for")
        return ", ".join(parts) + ("." if missing else ". Nothing left to ask for.")
    total = have + on_order + missing
    if not missing:
        if have and on_order:
            # Not "all 8": that read as the whole series with five of its
            # thirteen still on their way (2026-09-24).
            return (f"{have} of {total} in your library, {on_order} already on "
                    "order. Nothing left to ask for.")
        if have:
            return f"You already have all {have} that Audible lists."
        # Nothing to ask for and nothing here: every book is on order, held
        # back as unpublished, or dismissed. Claiming to own all zero of them
        # would be the one reading that is simply false.
        return f"Nothing left to ask for out of the {total} Audible lists."
    parts = [f"{have} of {total} in your library" if have
             else f"None of the {total} in your library"]
    if on_order:
        parts.append(f"{on_order} already on order")
    parts.append(f"{missing} to ask for")
    return ", ".join(parts) + "."


def search_rows(user: jellyfin.User, query: str) -> list[dict]:
    """One series, in the shape the audiobook search results are already in.

    The nextup route answers with its own hit shape; this is the same plan in
    the shape the recommendation screen's search has always decoded, because
    that screen is where a listener searches for a book and is therefore where
    they will look for a series. Two shapes rather than one because the two
    clients decode different keys, and quietly handing either the other's is
    the seam that cost a round here once already.

    `asin` is the *series* ASIN: it is real, unique, and the identifier the
    client keys a row on. `series` is the name that planned this and is what
    asking for it must send back -- `want_series` re-plans from a name and has
    no ASIN door -- so identity for the row and identity for the request are
    two fields, not one.
    """
    try:
        plans = plans_for(user, query)
    except Unavailable as exc:
        log.info("series search unresolved query=%r (%s)", query, exc)
        return []
    return [_search_row(planned) for planned in plans]


def _search_row(planned: dict) -> dict:
    """One planned series, in the recommendation screen's row shape."""
    have = _distinct_books(planned.get("have") or [])
    on_order = _distinct_books(planned.get("onOrder") or [])
    missing = len(planned.get("missing") or ())
    other_version = len(planned.get("otherVersion") or ())
    return {
        "asin": planned["seriesAsin"],
        "title": planned.get("catalogueName") or planned["series"],
        # A series is not written by one person and the row has no room to
        # claim it is. Empty rather than absent: the client requires the key.
        "authors": [],
        "narrators": [],
        "runtimeMinutes": None,
        # Owned is nothing left to ask for AND nothing outstanding; a series
        # every book of which is on order is `requested`, the same distinction
        # a single book draws.
        "owned": missing == 0 and on_order == 0,
        "requested": missing == 0 and on_order > 0,
        # Additive, and the reason a client can tell these rows apart: a server
        # that predates this sends no `kind` and every row is a book.
        "kind": SERIES_KIND,
        "series": planned["series"],
        "have": have,
        "onOrder": on_order,
        "missing": missing,
        "otherVersion": other_version,
        "detail": state_sentence(have, on_order, missing, other_version,
                                 planned.get("otherVersionReason") or OTHER_VERSION_REASON),
    }


def want_series(user: jellyfin.User, name: str,
                anchor_item_id: str | None = None, over_limit: bool = False,
                approved: bool = False, limit: int | None = None,
                follow: bool = False) -> dict:
    """Ask for the books of one series the library does not hold, bounded.

    Only what Audible has actually published: an unreleased volume is counted
    and named as such rather than asked for, because a request for a book that
    does not exist is one Listenarr searches for forever.

    Each book goes through `wants.want`, so a repeat is free, the ledger sees
    it, and Listenarr is handed the search. Bounded twice: by the tap limit,
    so one activation cannot become forty acquisitions, and for a capped
    account by what is left of the day. What was not asked for is counted,
    and the sentence says why.

    `over_limit`: what this tap would still have asked for once the day's
    allowance ran out waits for a keyholder, as one ask, instead of being left
    for tomorrow. `approved` is a keyholder's yes to that ask, made again on
    the asker's behalf: the allowance no longer bounds it, `limit` (how many
    books were waiting) does, and the books are free.

    `follow` is a person asking for the series themselves, rather than an
    approval or a release finishing an earlier ask: the series is followed
    from then on, and a book that comes out in it later is asked for on their
    behalf (`books.follow`).
    """
    planned = plan(user, name, anchor_item_id)
    missing = planned["missing"]
    limit = (min(config.SERIES_WANT_LIMIT, limit) if limit
             else config.SERIES_WANT_LIMIT)
    cap_hit = False
    requested: list[dict] = []
    failed: list[dict] = []
    for candidate in missing:
        if len(requested) + len(failed) >= limit:
            break
        remaining = None if approved else wants.allowance(user)
        if remaining is not None and remaining <= 0:
            cap_hit = True
            break
        metadata = listenarr.metadata_from_search_row(
            planned["rows"][candidate["asin"]], region=planned["region"])
        try:
            wants.want(user, candidate["asin"], candidate["title"],
                       metadata=metadata, **({"approved": True} if approved else {}))
        except wants.AllowanceExhausted:
            # Another request on this account landed between the check above
            # and the attempt. The cap held; only the accounting is owed.
            cap_hit = True
            break
        except wants.Denied as denied:
            # One book Listenarr would not take is not a reason to stop asking
            # for the others.
            failed.append({**candidate, "reason": str(denied)})
            continue
        requested.append(candidate)
        shelves.forget_asin(candidate["asin"])

    held_back = len(missing) - len(requested) - len(failed)
    waiting = 0
    goes_through = False
    if approved:
        ledger.drop_held(user.key, store.MEDIUM, name)
    elif cap_hit and held_back and over_limit and held.enabled():
        # The rest of this tap waits for a keyholder as one ask, not one per
        # book: it is one decision about one series.
        asked = {c["asin"] for c in requested + failed}
        left = [c for c in missing if c["asin"] not in asked]
        waiting = min(len(left), limit - len(requested) - len(failed))
        held.hold(user, store.MEDIUM, name, "series", {
            "title": planned.get("catalogueName") or name,
            "anchorItemId": anchor_item_id or "",
            "count": waiting,
            "titles": [c["title"] for c in left[:waiting]],
        }, "", "Books", wants.daily_cap(user),
            f"{_plural(waiting, 'more book')} of the series")
        goes_through = held.goes_through_by_itself(wants.daily_cap(user))
    if cap_hit and not requested and not failed and not waiting:
        log.warning("series want denied user=%s series=%r reason=daily-cap",
                    user.key, name)
    log.info("series want user=%s series=%r requested=%d failed=%d held_back=%d "
             "cap_hit=%s waiting=%d approved=%s", user.key, name, len(requested),
             len(failed), held_back, cap_hit, waiting, approved)
    following = False
    if follow and config.FOLLOW_SERIES:
        # Everything published now is this ask's business: asked for, on
        # order, held for a keyholder, or left for the next tap. Only a book
        # that is not out yet, or not listed at all, is a new one later.
        ledger.follow_series(user.key, name, anchor_item_id or "",
                             planned.get("catalogueName") or name,
                             published_keys(planned))
        following = True
        log.info("series followed user=%s series=%r", user.key, name)
    owned_count = _distinct_books(planned["have"])
    on_order_count = _distinct_books(planned["onOrder"])
    left_out_count = _distinct_books(planned["leftOut"])
    not_out_count = _distinct_books(planned["notOut"])
    other_version = [c["title"] for c in planned["otherVersion"]]
    return {
        "series": name,
        "seriesAsin": planned["seriesAsin"],
        "ownedCount": owned_count,
        "onOrderCount": on_order_count,
        "leftOutCount": left_out_count,
        "notOutCount": not_out_count,
        "otherVersionCount": len(other_version),
        "requested": [{"asin": c["asin"], "title": c["title"]} for c in requested],
        "failed": [{"asin": c["asin"], "title": c["title"], "reason": c["reason"]}
                   for c in failed],
        "heldBackCount": held_back,
        # How many of those wait for a keyholder rather than for tomorrow.
        "waitingForApprovalCount": waiting,
        # Whether books that come out in it later are asked for by themselves.
        "following": following,
        "message": sentence(
            name, owned_count=owned_count, on_order=on_order_count,
            left_out=left_out_count, not_out=not_out_count,
            requested=[c["title"] for c in requested],
            failed=[c["title"] for c in failed],
            held_back=held_back, cap_hit=cap_hit, missing=len(missing),
            other_version=other_version, other_reason=planned["otherVersionReason"],
            waiting=waiting, goes_through=goes_through)
        + (" " + FOLLOWING_SENTENCE if following else ""),
    }


#: Said after whatever else an ask for a whole series says, once it is followed.
FOLLOWING_SENTENCE = "New books in this series are asked for as they come out."


def published_keys(planned: dict) -> list[str]:
    """Every book of a planned series that is out, as `_identity` names it.

    A book not out yet is left off on purpose: the day it comes out it is a
    new book, which is what following a series is for.
    """
    return sorted({book["key"] for group in ("have", "onOrder", "leftOut",
                                             "missing", "otherVersion", "covered")
                   for book in planned.get(group) or []})


def _distinct_books(candidates: list[dict]) -> int:
    """Books, counting the two editions Audible lists of one book once, and an
    omnibus held or on its way as the books it brings: an omnibus of three is
    three books whether or not Audible also lists them one at a time."""
    return len({book for c in candidates for book in (c.get("collects") or [c["key"]])})


def _named(titles: list[str]) -> str:
    """Up to `NAMED_TITLES` titles, spoken, then a count of the rest."""
    shown = [t for t in titles[:NAMED_TITLES] if t]
    rest = len(titles) - len(titles[:NAMED_TITLES])
    text = ", ".join(shown)
    if rest > 0:
        text += f" and {rest} more"
    return text


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _other_version_clause(titles: list[str], reason: str) -> str:
    """Which books were held back for being another recording, by name, so
    any of them can still be asked for on its own."""
    one = len(titles) == 1
    return (f"{_plural(len(titles), 'book')} {'is' if one else 'are'} {reason}, "
            f"so {'it was' if one else 'they were'} not asked for: {_named(titles)}.")


def sentence(name: str, *, owned_count: int, on_order: int, left_out: int,
             requested: list[str], failed: list[str], held_back: int,
             cap_hit: bool, missing: int, not_out: int = 0,
             other_version: list[str] | None = None,
             other_reason: str = OTHER_VERSION_REASON,
             waiting: int = 0, goes_through: bool = False) -> str:
    """What to say about the outcome, in full, because the row that would have
    carried it is on another screen and the tap has nothing else to show for
    itself."""
    parts: list[str] = []
    other_version = other_version or []
    if not missing:
        if not on_order and not left_out and not not_out and not other_version:
            return (f"You already have every book Audible lists in {name}: "
                    f"{_plural(owned_count, 'book')}.")
        parts.append(f"You have {_plural(owned_count, 'book')} of {name}.")
        if on_order and not left_out and not not_out and not other_version:
            parts.append(
                f"The {_plural(on_order, 'book') if on_order != 1 else 'one'} you do not "
                f"have {'are' if on_order != 1 else 'is'} already being looked for.")
        elif on_order:
            parts.append(f"Another {_plural(on_order, 'book')} "
                         f"{'is' if on_order == 1 else 'are'} already being looked for.")
        if left_out:
            parts.append(f"{_plural(left_out, 'book')} you hid "
                         f"{'was' if left_out == 1 else 'were'} left out.")
        if not_out:
            parts.append(f"{_plural(not_out, 'book')} "
                         f"{'is' if not_out == 1 else 'are'} not out yet.")
        if other_version:
            parts.append(_other_version_clause(other_version, other_reason))
        return " ".join(parts)

    if requested:
        parts.append(f"Asked for {_plural(len(requested), 'book')} from {name}: "
                     f"{_named(requested)}.")
    if failed:
        parts.append(f"Could not ask for {_named(failed)}.")
    if held_back and waiting:
        # Past the allowance, the rest of the tap went to a keyholder.
        others = "the other" if requested or failed else "the next"
        parts.append(f"That is past today's limit for books, so {others} "
                     f"{_plural(waiting, 'book')} "
                     f"{'has' if waiting == 1 else 'have'} gone to "
                     f"{held.who_approves()} to approve.")
        if goes_through:
            parts.append("If they are still waiting when your allowance frees "
                         "up, they go through by themselves, as many at a time "
                         "as it has room for." if waiting > 1 else
                         "If it is still waiting when your allowance frees up, "
                         "it goes through by itself.")
        if held_back > waiting:
            more = held_back - waiting
            parts.append(f"{more} more {'book' if more == 1 else 'books'} "
                         "not asked for yet. Use this again for the next batch.")
    elif held_back:
        if cap_hit:
            if requested or failed:
                parts.append(f"That is today's allowance; {_plural(held_back, 'book')} "
                             "can wait until tomorrow.")
            else:
                parts.append(f"You have used today's requests. {_plural(held_back, 'book')} "
                             f"of {name} {'is' if held_back == 1 else 'are'} still missing.")
        else:
            parts.append(f"{held_back} more {'book' if held_back == 1 else 'books'} "
                         "not asked for yet. Use this again for the next batch.")
    if on_order:
        parts.append(f"Another {_plural(on_order, 'book')} "
                     f"{'is' if on_order == 1 else 'are'} already being looked for.")
    if left_out:
        parts.append(f"{_plural(left_out, 'book')} you hid "
                     f"{'was' if left_out == 1 else 'were'} left out.")
    if not_out:
        parts.append(f"{_plural(not_out, 'book')} "
                     f"{'is' if not_out == 1 else 'are'} not out yet.")
    if other_version:
        parts.append(_other_version_clause(other_version, other_reason))
    return " ".join(parts)
