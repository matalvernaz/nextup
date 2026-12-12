"""Run with python3 -B tests/box_set_preview.py. All examples are fictional."""
from dataclasses import replace
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.books.box_sets import (  # noqa: E402
    Contents, Edition, Entry, Receipt, Request, Volume, diagnose,
)


def example():
    request = Request("reader", "book", "B000000010", "ask-2", "outstanding")
    receipt = Receipt("reader", "book", "B000000010", "ask-2", "direct")
    edition = Edition(
        asin="B000000010", title="The River Trilogy", region="ca",
        authors=("Sam Fox",), narrators=("Robin Bell",), language="en",
        publisher="Willow Press", kind="box set", format="unabridged narration",
        released=True, minutes=910)
    entries = (
        Entry(1, "reading-A", "B000000001", "Headwaters", 280),
        Entry(2, "reading-B", "B000000002", "Rapids", 282),
        Entry(3, "reading-C", "B000000003", "The Estuary", 347),
    )
    contents = Contents(edition, "publisher manifest", 3, entries, complete=True)
    # The independent edition list can arrive in any order.
    volumes = (
        Volume("reading-C", replace(edition, kind="book", asin="B000000003",
                                    title="The Estuary", minutes=347)),
        Volume("reading-A", replace(edition, kind="book", asin="B000000001",
                                    title="Headwaters", minutes=280)),
        Volume("reading-B", replace(edition, kind="book", asin="B000000002",
                                    title="Rapids", minutes=282)),
    )
    return request, receipt, contents, volumes


if __name__ == "__main__":
    ask, proof, manifest, books = example()
    unknown = 0
    for label, receipt, candidates in (
        ("Complete evidence", proof, books),
        ("Missing recording", proof, books[:-1]),
        ("Older request of unknown origin", None, books),
    ):
        print(label)
        result = diagnose(ask, receipt, manifest, candidates)
        unknown += result.reason is not None
        print(result.report())
        print()
    print(f"Sets with unknown contents: {unknown}")
