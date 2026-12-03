"""A book shelf build logs how long each stretch of it took.

A build logged one line with no time in it. Learning that fourteen of one
account's twenty seven seconds were Jellyfin's listing and five were catalogue
searches took a profiler and a copy of the database (2026-12-03). The line a
build already writes now ends with each stretch and its seconds, so the next
slow build says where it was slow.
"""
import harness

harness.setup(AUDIBLE_REGIONS="us", JELLYFIN_USER="")
harness.no_book_ratings()

import re

from app import jellyfin, store
from app.books import audible, engine

check = harness.Check("a book build says where its time went")
store.init()
user = jellyfin.User(id="reader", name="Reader")

# --- the stopwatch, on a clock the test moves ---
clock = {"now": 100.0}
laps = engine._Laps(clock=lambda: clock["now"])
check.equal(str(laps), "", "nothing is claimed before a stretch has ended")
clock["now"] += 14.0
laps.lap("listing")
clock["now"] += 0.5
laps.lap("neighbours")
clock["now"] += 0.04
laps.lap("text")
check.equal(str(laps), "listing=14.0s neighbours=0.5s text=0.0s",
            "each stretch is timed from the end of the one before, in order")

# --- a whole build says each stretch at the end of the line it logs ---
logged: list[str] = []
engine.log.info = lambda fmt, *args: logged.append(fmt % args)
audible.sims = lambda asin: []
jellyfin.books = lambda uid: [
    {"Id": "read", "Name": "First Volume", "AlbumArtist": "A Writer",
     "UserData": {"Played": True}},
    {"Id": "next", "Name": "Second Volume", "AlbumArtist": "A Writer",
     "UserData": {"Played": False}}]
engine.run(user, update_playlist=False)
lines = [line for line in logged if line.startswith("run user=")]
check.equal(len(lines), 1, "a build logs one line about itself")
line = lines[0] if lines else ""
check.that(line.startswith("run user=reader library=2 seeds=1 "),
           f"which still starts with what was built: {line!r}")
seconds = r"=\d+\.\ds"
stretches = ["listing", "neighbours", "text", "owned", "discover", "saved"]
check.that(bool(re.search(" took " + " ".join(name + seconds for name in stretches) + "$", line)),
           f"and ends with each stretch in the order it ran, with its seconds: {line!r}")

harness.cleanup()
raise SystemExit(check.report())
