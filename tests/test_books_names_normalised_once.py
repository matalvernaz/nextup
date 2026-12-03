"""A name is normalised once, however many books are scored against it.

Scoring a shelf compares every book's authors, narrators and genres with the
taste profile, and normalised every name in the profile again for each book
it looked at: a million calls a build, three of its twenty seven seconds, for
a few thousand different names (2026-12-03).
"""
import harness

harness.setup(JELLYFIN_USER="")

from app.books import engine

check = harness.Check("book names normalised once")


def misses(function) -> int | None:
    """How many times a normaliser has had to work a name out, or None if it keeps none."""
    info = getattr(function, "cache_info", None)
    return info().misses if info is not None else None


affinity = {f"Author Number {n}": 1.0 for n in range(200)}
names = ["Author Number 7", "Somebody Else", "R. C. Joshua"]

for label, normaliser in (("a name", engine._norm), ("an author", engine._norm_author)):
    kept = misses(normaliser) is not None
    check.that(kept, f"{label}'s normalised form is remembered")
    if not kept:
        continue
    engine._matched_names(names, affinity, normaliser)
    engine._affinity_weight(names, affinity, normaliser)
    after_first = misses(normaliser)
    for _ in range(50):
        engine._matched_names(names, affinity, normaliser)
        engine._affinity_weight(names, affinity, normaliser)
    check.equal(misses(normaliser), after_first,
                f"fifty more books scored against the same profile work {label} out no more times")

# Remembering must not change the answers.
check.equal(engine._norm("  The  Colour: of Magic! "), "the colour of magic",
            "a title still loses its punctuation and spare spaces")
check.equal(engine._norm("  The  Colour: of Magic! "), "the colour of magic",
            "and reads the same the second time")
check.equal(engine._norm_author("R. C. Joshua"), engine._norm_author("RC Joshua"),
            "initials still join")
check.equal(engine._matched_names(names, affinity), ["Author Number 7"],
            "a profile still matches the names it holds")
check.equal(engine._affinity_weight(["Author Number 7", "Author Number 8"], affinity),
            min(engine.MAX_AFFINITY_WEIGHT, 2.0), "and still weighs them")

harness.cleanup()
raise SystemExit(check.report())
