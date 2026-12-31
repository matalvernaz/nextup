"""Nextread and Listenarr must choose the same primary audiobook series.

Audible sometimes lists an unnumbered franchise before the numbered sequence.
Filing on the first row loses the book number and puts the import in the wrong
series directory even though the provider returned the right coordinate.
"""
import os
import sys
from pathlib import Path

os.environ.setdefault("JELLYFIN_TOKEN", "test-token")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import harness

DB_PATH = harness.use("books-series-handoff")

from app import listenarr
from app.books import audible, credits

failures = []


def check(label, got, want):
    if got != want:
        failures.append(f"{label}: got {got!r}, wanted {want!r}")


search_result = {
    "asin": "B071F6R3FF",
    "lengthMinutes": 447,
    "title": "Annihilation",
    "series": [
        {"name": "Star Wars: Legends"},
        {
            "name": "Star Wars: The Old Republic - Legends",
            "position": "4",
            "asin": "SERIES-ASIN",
        },
    ],
}
metadata = listenarr._to_add_metadata(search_result, region="ca")
check("numbered search series is primary",
      metadata["series"], "Star Wars: The Old Republic - Legends")
check("numbered search position survives", metadata["seriesNumber"], "4")
check("all search memberships survive", len(metadata["seriesMemberships"]), 2)
check("search primary flags",
      [row["isPrimary"] for row in metadata["seriesMemberships"]], [False, True])

unnumbered = listenarr._to_add_metadata({
    "asin": "B0TEST",
    "title": "A Book",
    "series": [{"name": "First"}, {"name": "Second"}],
})
check("first series remains fallback when none is numbered",
      unnumbered["series"], "First")

thin = audible._thin({
    "asin": "B0THIN",
    "title": "Annihilation",
    "series": [
        {"title": "Star Wars: Legends"},
        {"title": "Star Wars: The Old Republic - Legends", "sequence": "4"},
    ],
})
check("sims retain the numbered series",
      thin["series"], "Star Wars: The Old Republic - Legends")
check("sims retain the series position", thin["series_position"], "4")

saved_product = audible.product
try:
    audible.product = lambda asin: {
        "title": "Annihilation",
        "_region": "ca",
        "runtime_length_min": search_result["lengthMinutes"],
        "series": [
            {"title": "Star Wars: Legends"},
            {
                "title": "Star Wars: The Old Republic - Legends",
                "sequence": "4",
                "asin": "SERIES-ASIN",
            },
        ],
    }
    direct = listenarr._from_audible_product("B071F6R3FF")
finally:
    audible.product = saved_product

check("search keeps the duration in minutes", metadata["runtime"], 447)
check("direct lookup uses the same minutes as search",
      (direct or {}).get("runtime"), metadata["runtime"])
check("numbered direct-product series is primary",
      (direct or {}).get("series"), "Star Wars: The Old Republic - Legends")
check("direct-product memberships survive",
      len((direct or {}).get("seriesMemberships") or []), 2)
check("direct-product primary flags",
      [row["isPrimary"] for row in (direct or {}).get("seriesMemberships") or []],
      [False, True])

# A repeated pen name cost an otherwise exact result an author conflict.
asin = search_result["asin"]
repeated = {**metadata, "authors": ["Penname Penname"]}
try:
    check("ordinary credits need no lookup",
          credits.verified_credit(asin, {**metadata, "authors": ["First Last"]})["authors"],
          ["First Last"])
    for label, record in [
        ("unknown edition", None),
        ("wrong edition", {"asin": "OTHER", "authors": [{"name": "Penname"}]}),
        ("different author", {"asin": asin, "authors": [{"name": "Someone Else"}]}),
        ("real repeated name", {"asin": asin, "authors": [{"name": "Penname Penname"}]}),
        ("multiple authors", {"asin": asin, "authors": [{"name": "Penname"}, {"name": "Other"}]}),
    ]:
        audible.product = lambda key: record
        check(label, credits.verified_credit(asin, repeated), repeated)
    audible.product = lambda key: {"asin": key, "authors": [{"name": "Penname"}]}
    check("confirmed single credit retains the rest of the edition",
          credits.verified_credit(asin, repeated), {**metadata, "authors": ["Penname"]})
    check("search row is unchanged", repeated["authors"], ["Penname Penname"])
finally:
    audible.product = saved_product

if failures:
    print("FAIL")
    for failure in failures:
        print("  " + failure)
    sys.exit(1)
print("test_series_handoff: all checks passed")
