"""What the catalogue said about a seed is kept, so a build does not ask again.

A book Audible lists nothing beside was searched for twice on every build:
the search found the copy the library already holds, which told the build
nothing new, and nothing remembered that it had been asked. Six of one
account's 143 seeds were like that, and their twelve searches were five of
each build's twenty seven seconds (2026-12-03).
"""
import harness

harness.setup(LISTENARR_URL="http://listenarr.invalid:4545",
              AUDIBLE_REGIONS="us", JELLYFIN_USER="")
harness.no_book_ratings()

import httpx

from app import jellyfin, listenarr, store
from app.books import audible, engine

check = harness.Check("book seed searches are remembered")
store.init()
user = jellyfin.User(id="reader", name="Reader")

#: What the catalogue answers every search with: an int is that HTTP status.
catalogue: dict = {"rows": []}
lookups: list[str] = []
neighbours_asked: list[str] = []
#: The neighbours each edition has, by its identifier.
neighbours_of: dict[str, list[dict]] = {}
neighbours = [{"asin": "NEIGHBOUR", "title": "Another Book",
               "authors": ["A Writer"]}]


def transport(request):
    if request.url.path == "/api/v1/library":
        return httpx.Response(200, json=[])
    lookups.append(request.url.params["query"])
    if isinstance(catalogue["rows"], int):
        return httpx.Response(catalogue["rows"])
    return httpx.Response(200, json={"results": catalogue["rows"]})


def sims(asin):
    neighbours_asked.append(asin)
    return neighbours_of.get(asin, [])


listenarr._client = lambda: httpx.Client(
    base_url="http://listenarr.invalid:4545", transport=httpx.MockTransport(transport))
audible.sims = sims


def book(ident, asin=""):
    found = {"Id": ident, "Name": "First Volume", "AlbumArtist": "A Writer",
             "UserData": {"Played": True}}
    if asin:
        found["ProviderIds"] = {"Audible": asin}
    return found


def edition(asin):
    return {"asin": asin, "title": "First Volume", "authors": [{"name": "A Writer"}]}


def searches(run) -> int:
    """How many catalogue searches one call makes."""
    before = len(lookups)
    run()
    return len(lookups) - before


# --- a book Audible lists nothing beside, found only as the copy held ---
catalogue["rows"] = [edition("OWN")]
alone = book("alone", "OWN")
check.equal(searches(lambda: engine._seed_sims(alone)), 2,
            "the first build asks the catalogue, by title and by title and author")
check.equal(store.get_audible_alias("OWN"), "OWN",
            "finding only the copy already held is remembered as that copy")
check.equal(searches(lambda: engine._seed_sims(alone)), 0,
            "the next build does not ask the catalogue again")
check.equal(engine._seed_sims(alone), [], "and still has no neighbours to offer")

# Remembering which edition it is must not stop its neighbours being asked for.
neighbours_of["OWN"] = neighbours
check.equal(searches(lambda: check.equal(
    engine._seed_sims(alone), neighbours,
    "neighbours that appear later are found")), 0,
    "without the catalogue being searched for them")
neighbours_of.clear()

# --- another edition, which has no neighbours either ---
catalogue["rows"] = [edition("OTHER")]
dead = book("dead", "DEAD")
check.equal(searches(lambda: engine._seed_sims(dead)), 2,
            "a book whose own identifier leads nowhere is searched for once")
check.equal(store.get_audible_alias("DEAD"), "OTHER",
            "the edition the catalogue named is kept")
neighbours_asked.clear()
check.equal(searches(lambda: engine._seed_sims(dead)), 0,
            "and the catalogue is not asked for it again")
check.that("OTHER" in neighbours_asked,
           f"that edition's neighbours are still asked for: {neighbours_asked}")
neighbours_of["OTHER"] = neighbours
check.equal(engine._seed_sims(dead), neighbours,
            "so they are offered as soon as it has some")
neighbours_of.clear()

# --- no identifier of its own ---
catalogue["rows"] = [edition("FOUND")]
unnamed = book("unnamed")
check.equal(searches(lambda: engine._seed_sims(unnamed)), 2,
            "a book with no identifier is searched for")
check.equal(store.get_audible_alias("item:unnamed"), "FOUND",
            "and what was found is kept")
check.equal(searches(lambda: engine._seed_sims(unnamed)), 0,
            "so it is not searched for again")

# --- the answer is only good for as long as the alias is ---
catalogue["rows"] = [edition("OWN")]
with store.db() as conn:
    conn.execute("UPDATE audible_aliases SET resolved_at=0")
check.equal(store.get_audible_alias("OWN"), None, "an old answer is no answer")
check.equal(searches(lambda: engine._seed_sims(alone)), 2,
            "so the catalogue is asked again once the answer has lapsed")
check.equal(store.get_audible_alias("OWN"), "OWN", "and the new answer is kept")

# --- an outage is not an answer ---
catalogue["rows"] = 503
outage = book("outage", "QUIET")
check.equal(engine._seed_sims(outage), [], "a catalogue outage fails no build")
check.equal(store.get_audible_alias("QUIET"), None,
            "and is not remembered as what the catalogue said")
catalogue["rows"] = [edition("QUIET")]
check.equal(searches(lambda: engine._seed_sims(outage)), 2,
            "so the catalogue is asked as soon as it answers again")

# --- nothing found at all is still remembered as nothing ---
catalogue["rows"] = []
missing = book("missing", "GONE")
engine._seed_sims(missing)
check.equal(store.get_audible_alias("GONE"), "", "no edition is kept as none")
check.equal(searches(lambda: engine._seed_sims(missing)), 0,
            "and not searched for again")

# --- and a whole build, twice ---
catalogue["rows"] = [edition("SEED")]
jellyfin.books = lambda uid: [
    book("seed", "SEED"),
    {"Id": "next", "Name": "Second Volume", "AlbumArtist": "A Writer",
     "UserData": {"Played": False}}]
check.equal(searches(lambda: engine.run(user, update_playlist=False)), 2,
            "a first build searches for its one seed with no neighbours")
check.equal(searches(lambda: engine.run(user, update_playlist=False)), 0,
            "a second build searches for nothing")

harness.cleanup()
raise SystemExit(check.report())
