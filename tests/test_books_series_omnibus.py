"""An omnibus is the books it collects, not a book of its own.

Matt, 2026-12-03, after asking EchoFin for the rest of Ether Collapse: NextUp
asked for "Ether Collapse Omnibus, Books 1-3" as the one book missing, while
books 1 to 5 were all in the library. Audible files an omnibus at a span of the
series ("1-3"), and the planner read the span as a position no book of the
library's matched. The same span put "Artorian's Archives Omnibus: Books 1-3"
first on his Discover shelf while the library held books 1 to 9. In his words:
"I don't want books like that to be recommended or suggested as part of the
series if I already have all the books it would cover."

What is settled here: a series plan asks for an omnibus only where it is the
one way to get a book it collects, holding one counts as holding its books,
a followed series never asks for one later for a book already accounted for,
and Discover does not suggest one whose every book the library holds.
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("JELLYFIN_TOKEN", "test-token")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import harness

DB_PATH = harness.use("books-series-omnibus")

harness.discard(DB_PATH)

from app import jellyfin, listenarr
from app import store as ledger
from app.books import adapter, audible, engine, follow, series, shelves, store

store.init()

check = harness.Check("omnibus spans")
matt = jellyfin.User(id="user-matt", name="matt", is_admin=True)

AUTHOR = "Ryan DeBruyn"


def book(item_id, name, series_name, index, asin, author=AUTHOR):
    """A library book as Jellyfin lists it."""
    return {"Id": item_id, "Name": name, "SeriesName": series_name,
            "IndexNumber": index, "People": [{"Name": author, "Type": "Author"}],
            "ProviderIds": {"Audible": asin}}


def row(asin, title, position, series_asin, series_name, author=AUTHOR):
    """One book of a series as Audible lists it, trimmed to what a plan reads."""
    return {"asin": asin, "title": title, "authors": [{"name": author}],
            "narrators": [{"name": "Travis Baldree"}], "lengthMinutes": 600,
            "releaseDate": "2020-01-01",
            "series": [{"asin": series_asin, "name": series_name, "position": position}]}


LIBRARY: list[dict] = []
PRODUCTS: dict[str, dict] = {}
SERIES_BOOKS: dict[str, list[dict]] = {}
CANDIDATES: dict[str, list[dict]] = {}


def series_of(name, series_asin, books, held, omnibuses=(), held_omnibus=None):
    """Lay out one series: the books Audible lists and the ones the library holds.

    `books` are (number, title) at whole or half positions; `held` the numbers
    the library holds; `omnibuses` (asin, title, span) rows Audible also lists;
    `held_omnibus` the asin of one the library holds instead of its books.
    """
    prefix = series_asin.replace("SER-", "")
    listing = []
    for number, title in books:
        asin = f"{prefix}{str(number).replace('.', 'H')}"
        listing.append(row(asin, title, str(number), series_asin, name))
        if number in held:
            index = int(number) if float(number).is_integer() else None
            LIBRARY.append(book(f"{prefix}-{number}", title, name, index, asin))
            PRODUCTS[asin] = {"title": title, "_region": "ca", "series": [
                {"title": name, "sequence": str(number), "asin": series_asin}]}
    for asin, title, span in omnibuses:
        listing.append(row(asin, title, span, series_asin, name))
        if asin == held_omnibus:
            LIBRARY.append(book(f"{prefix}-omnibus", title, name, None, asin))
            PRODUCTS[asin] = {"title": title, "_region": "ca", "series": [
                {"title": name, "sequence": span, "asin": series_asin}]}
    SERIES_BOOKS[series_asin] = listing
    CANDIDATES[name] = [{"asin": series_asin, "name": name, "region": "ca"}]


# The live case: every book held, the omnibus listed beside them.
EC = "Ether Collapse"
series_of(EC, "SER-EC", [(1, "Equalize"), (2, "Excise"), (3, "Earthdom"),
                         (4, "Equatorial"), (5, "Emulation")], {1, 2, 3, 4, 5},
          [("B0DK7PM7ZW", "Ether Collapse Omnibus, Books 1-3 in a Post-Apocalyptic LitRPG",
            "1-3")])
# Nothing held: the books one at a time, never the omnibus beside them.
series_of("Fresh Saga", "SER-FS", [(n, f"Fresh Saga {n}") for n in range(1, 5)], set(),
          [("FSOMNI", "Fresh Saga Omnibus, Books 1-3", "1-3")])
# Two of three held: the third on its own.
series_of("Partial Saga", "SER-PS", [(n, f"Partial Saga {n}") for n in range(1, 4)], {1, 2},
          [("PSOMNI", "Partial Saga Omnibus, Books 1-3", "1-3")])
# Book 3 is sold only inside the omnibus: then it is the way to get book 3.
series_of("Only Saga", "SER-OS", [(1, "Only Saga 1"), (2, "Only Saga 2"), (4, "Only Saga 4")],
          {1, 2}, [("OSOMNI", "Only Saga Omnibus, Books 1-3", "1-3")])
# The library holds the omnibus, and Audible lists its books one at a time too.
series_of("Kept Saga", "SER-KS", [(n, f"Kept Saga {n}") for n in range(1, 5)], set(),
          [("KSOMNI", "Kept Saga Omnibus, Books 1-3", "1-3")], held_omnibus="KSOMNI")
# The library holds the omnibus, and its books are listed nowhere else.
series_of("Bundle Saga", "SER-BS", [(4, "Bundle Saga 4")], set(),
          [("BSOMNI", "Bundle Saga Omnibus, Books 1-3", "1-3")], held_omnibus="BSOMNI")
# A novella at 3.5, which the omnibus "1-3.5" also collects.
series_of("Novella Saga", "SER-NS", [(1, "Novella Saga 1"), (2, "Novella Saga 2"),
                                     (3, "Novella Saga 3"), (3.5, "Novella Saga Interlude")],
          {1, 2, 3}, [("NSOMNI", "Novella Saga, Books 1-3.5", "1-3.5")])
# Book 3 hidden by the listener: the omnibus must not bring it back.
series_of("Hidden Saga", "SER-HS", [(n, f"Hidden Saga {n}") for n in range(1, 4)], {1, 2},
          [("HSOMNI", "Hidden Saga Omnibus, Books 1-3", "1-3")])
# A followed series: book 6 and the omnibus of 4 to 6 come out after the ask.
series_of("Follow Saga", "SER-FO", [(n, f"Follow Saga {n}") for n in range(1, 7)],
          {1, 2, 3, 4, 5}, [("FOOMNI", "Follow Saga Omnibus, Books 4-6", "4-6")])
# Book 1 is here, but Audible no longer lists it on its own.
series_of("Unlisted Saga", "SER-UN", [(2, "Unlisted Saga 2"), (3, "Unlisted Saga 3"),
                                      (4, "Unlisted Saga 4")], {2, 3},
          [("UNOMNI", "Unlisted Saga Omnibus, Books 1-3", "1-3")])
LIBRARY.append(book("UN-1", "Unlisted Saga 1", "Unlisted Saga", 1, "UNX1"))
# A novella at 2.5, inside "Books 1-3", listed only as a dramatization.
series_of("Between Saga", "SER-BE", [(1, "Between Saga 1"), (2, "Between Saga 2"),
                                     (2.5, "Between Saga Interlude (Dramatized Adaptation)"),
                                     (3, "Between Saga 3")], {1, 2, 3},
          [("BEOMNI", "Between Saga Omnibus, Books 1-3", "1-3")])
# The novella at 3.5 is announced on its own, and the omnibus ending on it is out.
series_of("Soon Saga", "SER-SO", [(1, "Soon Saga 1"), (2, "Soon Saga 2"), (3, "Soon Saga 3"),
                                  (3.5, "Soon Saga Interlude")], {1, 2, 3},
          [("SOOMNI", "Soon Saga, Books 1-3.5", "1-3.5")])
next(r for r in SERIES_BOOKS["SER-SO"] if r["asin"] == "SO3H5")["releaseDate"] = "2099-01-01"
# "1-3.5" with no row at 3.5: an end nothing here could say is held.
series_of("Coda Saga", "SER-CO", [(1, "Coda Saga 1"), (2, "Coda Saga 2"), (3, "Coda Saga 3")],
          {1, 2, 3}, [("COOMNI", "Coda Saga, Books 1-3.5", "1-3.5")])
# The library holds the "1-3.5" omnibus, and the novella at its end is listed alone.
series_of("Held Novella Saga", "SER-HN",
          [(n, f"Held Novella Saga {n}") for n in (1, 2, 3, 3.5)], set(),
          [("HNOMNI", "Held Novella Saga, Books 1-3.5", "1-3.5")], held_omnibus="HNOMNI")
# The library holds the omnibus, and Audible lists only two of its books alone.
series_of("Part Kept Saga", "SER-PK", [(1, "Part Kept Saga 1"), (2, "Part Kept Saga 2"),
                                       (4, "Part Kept Saga 4")], set(),
          [("PKOMNI", "Part Kept Saga Omnibus, Books 1-3", "1-3")], held_omnibus="PKOMNI")
# Nothing held, and the omnibus has already been asked for.
series_of("Ordered Saga", "SER-OR", [(n, f"Ordered Saga {n}") for n in range(1, 5)], set(),
          [("OROMNI", "Ordered Saga Omnibus, Books 1-3", "1-3")])
# Books 1, 2 and 4 held, book 3 sold only inside two omnibuses, "1-3" and "2-4".
# Here the first is already asked for.
series_of("Gap Saga", "SER-GA", [(1, "Gap Saga 1"), (2, "Gap Saga 2"), (4, "Gap Saga 4")],
          {1, 2, 4}, [("GA13", "Gap Saga Omnibus, Books 1-3", "1-3"),
                      ("GA24", "Gap Saga Omnibus, Books 2-4", "2-4")])
# The same, with neither asked for yet.
series_of("Gap Pair Saga", "SER-GB", [(1, "Gap Pair Saga 1"), (2, "Gap Pair Saga 2"),
                                      (4, "Gap Pair Saga 4")],
          {1, 2, 4}, [("GB13", "Gap Pair Saga Omnibus, Books 1-3", "1-3"),
                      ("GB24", "Gap Pair Saga Omnibus, Books 2-4", "2-4")])
# Books 3 and 6 sold only inside omnibuses, "1-3" listed ahead of "1-6".
series_of("Box Saga", "SER-BX", [(n, f"Box Saga {n}") for n in (1, 2, 4, 5)], {1, 2, 4, 5},
          [("BX13", "Box Saga Omnibus, Books 1-3", "1-3"),
           ("BX16", "Box Saga, The Complete Series, Books 1-6", "1-6")])
# Book 3 sold only inside "3-4", and book 4 sold alone as well.
series_of("Inside Saga", "SER-IN", [(1, "Inside Saga 1"), (2, "Inside Saga 2"),
                                    (4, "Inside Saga 4")], {1, 2},
          [("IN34", "Inside Saga Omnibus, Books 3-4", "3-4")])
# Eight books sold only inside "3-7", "1-4" and "5-8": the last two are enough.
series_of("Triple Saga", "SER-TR", [], set(),
          [("TR37", "Triple Saga, Books 3-7", "3-7"), ("TR14", "Triple Saga, Books 1-4", "1-4"),
           ("TR58", "Triple Saga, Books 5-8", "5-8")])
# Books 1 and 2 held, and the omnibus of 1 to 3 already asked for.
series_of("Ordered Part Saga", "SER-OP", [(n, f"Ordered Part Saga {n}") for n in range(1, 5)],
          {1, 2}, [("OPOMNI", "Ordered Part Saga Omnibus, Books 1-3", "1-3")])

jellyfin.books = lambda user_id: [dict(item) for item in LIBRARY]
audible.product = lambda asin: PRODUCTS.get(asin)
listenarr.series_books = lambda asin, region=None: SERIES_BOOKS.get(asin)
listenarr.series_candidates = lambda name, region=None: CANDIDATES.get(name, [])

added: list[str] = []


def fake_add(asin, monitored=True, metadata=None):
    added.append(asin)
    return listenarr.AddResult(True, "Sent to Listenarr", len(added),
                               (metadata or {}).get("title") or "", ())


listenarr.add = fake_add
listenarr.enqueue_search = lambda audiobook_id: True


def asins(group):
    return sorted(c["asin"] for c in group)


# --- every book held: the omnibus is neither missing nor a book you have -----
planned = series.plan(matt, EC)
check.equal(asins(planned["missing"]), [], "nothing missing when books 1 to 5 are held")
check.equal(asins(planned.get("covered", [])), ["B0DK7PM7ZW"], "the omnibus is covered by them")
check.equal(len(planned["have"]), 5, "five books held, not six")
check.that("#1-3" in series.published_keys(planned),
           "a covered omnibus is known, so following never takes it for a new book")
asked = series.want_series(matt, EC)
check.equal(asked["requested"], [], "asking for the series asks for nothing")
check.that("B0DK7PM7ZW" not in added, "the omnibus never reaches Listenarr")
check.equal(asked["message"],
            "You already have every book Audible lists in Ether Collapse: 5 books.",
            "and the sentence says the series is complete")

# Asked for before this rule: still covered, not reported as on its way.
store.record_request(matt.key, "B0DK7PM7ZW", "Ether Collapse Omnibus, Books 1-3")
recorded = series.plan(matt, EC)
check.equal(asins(recorded["onOrder"]), [], "an omnibus already asked for is not on order")
check.equal(asins(recorded.get("covered", [])), ["B0DK7PM7ZW"], "it is covered like any other")

# --- nothing held: each book on its own, the omnibus not as well -------------
fresh = series.plan(matt, "Fresh Saga")
check.equal(asins(fresh["missing"]), ["FS1", "FS2", "FS3", "FS4"],
            "every book asked for one at a time")
check.equal(asins(fresh.get("covered", [])), ["FSOMNI"],
            "the omnibus is not asked for beside its own books")

# --- two of three held: the third alone ---------------------------------------
partial = series.plan(matt, "Partial Saga")
check.equal(asins(partial["missing"]), ["PS3"], "only the book not held")
check.equal(asins(partial.get("covered", [])), ["PSOMNI"], "not the omnibus that repeats two held books")

# --- the omnibus is the only way to get book 3 --------------------------------
only = series.plan(matt, "Only Saga")
check.equal(asins(only["missing"]), ["OS4", "OSOMNI"],
            "an omnibus is asked for when a book in it is sold nowhere else")

# --- holding the omnibus is holding its books ---------------------------------
kept = series.plan(matt, "Kept Saga")
check.equal(asins(kept["missing"]), ["KS4"], "books 1 to 3 are not asked for again")
check.equal(asins(kept["have"]), ["KS1", "KS2", "KS3", "KSOMNI"],
            "they count as held, beside the omnibus that holds them")
check.equal(series._distinct_books(kept["have"]), 3, "and the omnibus is not counted twice")
check.equal(series.want_series(matt, "Kept Saga")["ownedCount"], 3,
            "three books held, through the omnibus")

bundle = series.plan(matt, "Bundle Saga")
check.equal(asins(bundle["have"]), ["BSOMNI"],
            "an omnibus held is counted when its books are listed nowhere else")
check.equal(asins(bundle["missing"]), ["BS4"], "and the next book is the gap")
check.equal(series._search_row(bundle)["have"], 3,
            "an omnibus of three held counts as three books, not one")
check.equal(adapter._series_hit(bundle, "Bundle Saga")["overview"], series.state_sentence(3, 0, 1),
            "and the search row says so too")

part_kept = series.plan(matt, "Part Kept Saga")
check.equal(asins(part_kept["missing"]), ["PK4"], "only book 4, with two of 1 to 3 listed alone")
check.equal(series._distinct_books(part_kept["have"]), 3,
            "three books held, whichever of them Audible lists alone")

# --- a novella inside the span ------------------------------------------------
novella = series.plan(matt, "Novella Saga")
check.equal(asins(novella["missing"]), ["NS3H5"], "the novella on its own")
check.equal(asins(novella.get("covered", [])), ["NSOMNI"],
            "not the omnibus of three held books and the novella")

# --- a held book Audible has no row for is still held ---------------------------
unlisted = series.plan(matt, "Unlisted Saga")
check.equal(asins(unlisted["missing"]), ["UN4"], "only book 4, the one not here")
check.equal(asins(unlisted.get("covered", [])), ["UNOMNI"],
            "not the omnibus of three held books, one with no row of its own")

# --- a novella inside "Books 1-3" is not taken to be in it ----------------------
between = series.plan(matt, "Between Saga")
check.equal(asins(between["otherVersion"]), ["BE2H5"], "the novella is only a dramatization")
check.equal(asins(between["missing"]), [], "and the omnibus is not asked for to get it")
check.equal(asins(between.get("covered", [])), ["BEOMNI"], "the omnibus is books 1 to 3")

# --- a novella announced on its own waits for itself ----------------------------
soon = series.plan(matt, "Soon Saga")
check.equal(asins(soon["notOut"]), ["SO3H5"], "the novella is not out yet")
check.equal(asins(soon["missing"]), [], "and the omnibus ending on it is not asked for meanwhile")
check.equal(asins(soon.get("covered", [])), ["SOOMNI"], "it is covered")

# --- an end with no row of its own is not counted -------------------------------
coda = series.plan(matt, "Coda Saga")
check.equal(asins(coda["missing"]), [], "nothing to ask for when books 1 to 3 are here")
check.equal(asins(coda.get("covered", [])), ["COOMNI"], "the 1-3.5 omnibus is covered by them")

# --- holding the omnibus holds the novella at its end ---------------------------
held_novella = series.plan(matt, "Held Novella Saga")
check.equal(asins(held_novella["missing"]), [], "the novella at 3.5 is not asked for again")
check.equal(asins(held_novella["have"]), ["HN1", "HN2", "HN3", "HN3H5", "HNOMNI"],
            "all four count as held, through the omnibus")
check.equal(series._distinct_books(held_novella["have"]), 4, "four books, the novella one of them")

# --- an omnibus already asked for brings its books -------------------------------
store.record_request(matt.key, "OROMNI", "Ordered Saga Omnibus, Books 1-3")
ordered = series.plan(matt, "Ordered Saga")
check.equal(asins(ordered["missing"]), ["OR4"], "books 1 to 3 are not asked for beside it")
check.equal(asins(ordered["onOrder"]), ["OR1", "OR2", "OR3", "OROMNI"],
            "they are on their way, in the omnibus")
check.equal(series._search_row(ordered)["onOrder"], 3, "three books on order, not four")
check.equal(asins(ordered.get("covered", [])), [], "and the order is not hidden as covered")

store.record_request(matt.key, "OPOMNI", "Ordered Part Saga Omnibus, Books 1-3")
ordered_part = series.plan(matt, "Ordered Part Saga")
check.equal(asins(ordered_part["missing"]), ["OP4"], "book 3 is not asked for beside it")
check.equal(asins(ordered_part["onOrder"]), ["OP3", "OPOMNI"], "book 3 is on its way in it")
check.equal(series._distinct_books(ordered_part["onOrder"]), 1,
            "one book on order: the two held ones are not coming again")

# --- one omnibus is enough for a book two of them bring ---------------------------
store.record_request(matt.key, "GA13", "Gap Saga Omnibus, Books 1-3")
gap = series.plan(matt, "Gap Saga")
check.equal(asins(gap["missing"]), [], "book 3 is on its way in 1-3, so 2-4 is not asked for")
check.equal(asins(gap["onOrder"]), ["GA13"], "1-3 is on order")
check.equal(asins(gap.get("covered", [])), ["GA24"], "2-4 is covered by it and the held books")

gap_pair = series.plan(matt, "Gap Pair Saga")
check.equal(asins(gap_pair["missing"]), ["GB13"], "one omnibus asked for book 3, not two")
check.equal(asins(gap_pair.get("covered", [])), ["GB24"], "the second brings nothing new")

box = series.plan(matt, "Box Saga")
check.equal(asins(box["missing"]), ["BX16"], "the one omnibus that brings both books 3 and 6")
check.equal(asins(box.get("covered", [])), ["BX13"], "not 1-3 as well, listed first or not")

triple = series.plan(matt, "Triple Saga")
check.equal(asins(triple["missing"]), ["TR14", "TR58"], "1-4 and 5-8 bring all eight books")
check.equal(asins(triple.get("covered", [])), ["TR37"],
            "3-7 is dropped, though it was picked first for bringing the most")

# --- an omnibus asked for does not stop a book sold alone being asked for alone --
inside = series.plan(matt, "Inside Saga")
check.equal(asins(inside["missing"]), ["IN34", "IN4"],
            "book 4 on its own, and the omnibus only for book 3")

# --- a hidden book stays hidden -----------------------------------------------
ledger.dismiss(matt.key, "HS3")
hidden = series.plan(matt, "Hidden Saga")
check.equal(asins(hidden["leftOut"]), ["HS3"], "book 3 is left out as hidden")
check.equal(asins(hidden["missing"]), [], "and the omnibus does not bring it back")
check.equal(asins(hidden.get("covered", [])), ["HSOMNI"], "it is covered")

# --- following: a later omnibus of books accounted for is not a new book ------
follow.notices.new_in_series = lambda *args, **kwargs: None
before = len(added)
followed = {"user_key": matt.key, "series": "Follow Saga", "anchor_item_id": "",
            "title": "Follow Saga", "known": ["#1", "#2", "#3", "#4", "#5"]}
found = follow._look(matt, followed, {})
check.equal([book["asin"] for book in found], ["FO6"],
            "the new book is asked for, the new omnibus of 4 to 6 is not")
check.equal(added[before:], ["FO6"], "only book 6 reaches Listenarr")

# --- reading a span -------------------------------------------------------------
check.equal(engine.series_span("1-3"), (1.0, 3.0), "a span")
check.equal(engine.series_span("1-3.5"), (1.0, 3.5), "a span ending on a half")
check.equal(engine.series_span(" 4 – 6 "), (4.0, 6.0), "an en dash and spaces")
check.equal(engine.series_span("3"), None, "one book is not a span")
check.equal(engine.series_span("3-1"), None, "a span that runs backwards is not one")
check.equal(engine.series_span("1, Thomas and Friends"), None, "words are not a span")
check.equal(engine.series_span(None), None, "no position")
check.equal(engine.span_books((1.0, 3.5)), {1.0, 2.0, 3.0}, "the whole books of 1-3.5")
check.equal(engine.series_span("1-1000"), (1.0, 1000.0), "a thousand books is still a span")
check.equal(engine.series_span("1-1001"), None, "more is no span")
check.equal(engine.series_span("1-1000000000"), None, "a billion is no span, and no set of a billion")

# --- Discover: the omnibus of books the library holds is owned ----------------
ARTORIAN = "Artorian's Archives"
DAKOTA = "Dakota Krout"
nine = [book(f"aa{n}", f"Artorian Book {n}", ARTORIAN, n, f"AA{n}", author=DAKOTA)
        for n in range(1, 10)]
suggestion = {"asin": "B09M93J8GH",
              "title": "Artorian's Archives Omnibus: Books 1-3 in a Divine Dungeon Series",
              "authors": ["Dennis Vanderkerken", DAKOTA],
              "series": ARTORIAN, "series_position": "1-3"}
owned = engine._owned_index(nine)
check.that(engine._already_owned(suggestion, *owned),
           "the live case: books 1 to 9 held, the omnibus of 1 to 3 is owned")
check.that(not engine._already_owned(suggestion, *engine._owned_index(nine[:2])),
           "two of its three books held is not all of them")
stranger = [book(f"u{n}", f"Another Book {n}", ARTORIAN, n, f"UU{n}", author="Someone Else")
            for n in range(1, 4)]
check.that(not engine._already_owned(suggestion, *engine._owned_index(stranger)),
           "another author's series of the same name does not cover it")
anonymous = [{"Id": f"n{n}", "Name": f"Untagged {n}", "SeriesName": ARTORIAN,
              "IndexNumber": n} for n in range(1, 4)]
check.that(engine._already_owned(suggestion, *engine._owned_index(anonymous)),
           "a held book with no author is taken at its position")
check.that(engine._already_owned({**suggestion, "series_position": "1-3.5"}, *owned),
           "a half-numbered end is not something the library can be asked about")
check.that(not engine._already_owned(
    {**suggestion, "series_position": "8-10"}, *owned),
           "a span running past what is held is not owned")
check.that(not engine._already_owned({**suggestion, "series": ["not", "a", "name"]}, *owned),
           "a series that is not a name is no reason to call it owned")
check.that(not engine._already_owned(
    {"asin": "AA99", "title": "Artorian Book 10", "authors": [DAKOTA],
     "series": ARTORIAN, "series_position": "10"}, *owned),
           "one book not held is still offered")

shelf = {"discover": [suggestion, {"asin": "B0OTHER", "title": "Something Else",
                                   "authors": ["A Writer"], "series": None,
                                   "series_position": None}]}
check.equal([r["asin"] for r in shelves.unowned_suggestions(shelf, owned)["discover"]],
            ["B0OTHER"], "a shelf already built stops offering it")

harness.discard(DB_PATH)
sys.exit(check.report())
