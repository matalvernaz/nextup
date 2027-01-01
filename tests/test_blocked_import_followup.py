"""What happens after a refused download's import is asked for, and when nothing is.

The other half of `test_blocked_imports`: a tool that does not answer, an
import that ends with the download still refused, what is remembered of a
download from one look to the next, the pass made for the downloads no list
is waiting on, and the setting that turns it all off.
"""
import harness

harness.setup(
    RADARR_URL="http://radarr.invalid", RADARR_API_KEY="k",
    RADARR_QUALITY_PROFILE_ID="4",
    SONARR_URL="http://sonarr.invalid", SONARR_API_KEY="k",
    SONARR_QUALITY_PROFILE_ID="4",
    JELLYFIN_USER="",
)

from app import blocked_imports, config, phases, queue_details, store  # noqa: E402
from fake_arr import (HOUR, MINUTE, RADARR, SONARR, T0, film, look,  # noqa: E402
                      start_over, wonders)

check = harness.Check("blocked import follow-up")
store.init()

# --- a tool that does not answer ---------------------------------------------------------

start_over()
download = wonders(1)
SONARR.down.add("/parse")
check.equal(look("series"), {download},
            "a look the tool does not answer is not a refusal: the download stays in hand")
check.equal(look("series", T0 + 5 * MINUTE), {download}, "and after a second")
check.equal(look("series", T0 + 10 * MINUTE), set(),
            "after a third it is left for a person")
SONARR.down.clear()
check.equal(look("series", T0 + 15 * MINUTE), set(),
            "and stays left though the tool is answering again")
check.equal(SONARR.commands, [], "no import was asked for on a name nobody read")

start_over()
download = wonders(1)
SONARR.down.add("/parse")
look("series")
SONARR.down.clear()
check.equal(look("series", T0 + 5 * MINUTE), {download},
            "a tool that answers the second look")
check.equal(len(SONARR.commands), 1, "is asked for the import then")

# --- an import that does not take --------------------------------------------------------

start_over()
download = wonders(1)
look("series")
SONARR.finish(imported=False)
check.equal(look("series", T0 + MINUTE), {download},
            "an import just ended is given a moment for the queue to catch up")
check.equal(look("series", T0 + 2 * MINUTE), {download}, "a minute more")
check.equal(look("series", T0 + 5 * MINUTE), set(),
            "a download still refused after that is left for a person")
check.equal(len(SONARR.commands), 1, "and is not asked for again")
found = (queue_details.assess_now("series") or {}).get("tvdb:432335")
check.equal(found and found.phase, phases.IMPORT_BLOCKED,
            "so it reads as refused and its asker is told after all")

start_over()
download = wonders(1)
look("series")
SONARR.finish(status="failed", imported=False)
look("series", T0 + MINUTE)
check.equal(look("series", T0 + 5 * MINUTE), set(),
            "an import the tool says failed ends the same way")

start_over()
download = wonders(1)
look("series")
check.equal(look("series", T0 + 10 * MINUTE), {download},
            "an import the tool says it has started is in hand ten minutes on")
check.equal(look("series", T0 + HOUR), {download},
            "and an hour on, still running")
check.equal(look("series", T0 + 2 * HOUR), set(),
            "one still running after two hours is left for a person")

start_over()
download = wonders(1)
look("series")
SONARR.down.update(f"/command/{command['id']}" for command in SONARR.commands)
check.equal(look("series", T0 + MINUTE), {download},
            "a tool that cannot say how the import is going has not ended it")
SONARR.down.clear()
check.equal(look("series", T0 + 10 * MINUTE), {download},
            "so an import it says is still running ten minutes on is still in hand")
SONARR.commands.clear()
check.equal(look("series", T0 + 11 * MINUTE), {download},
            "an import the tool has no record of any more is over")
check.equal(look("series", T0 + 15 * MINUTE), set(),
            "and a download still refused after it is left for a person")

# A tool that takes the import and says nothing readable back is not asked again.
start_over()
download = wonders(1)
SONARR.mute = True
check.equal(look("series"), {download},
            "an import the tool took without saying which command it is, is in hand")
check.equal(look("series", T0 + HOUR), {download}, "and still is an hour on")
check.equal(len(SONARR.commands), 1, "without being asked for a second time")
check.equal(SONARR.reads_of("/command/None"), 0, "or asked after by a number it never gave")
check.equal(look("series", T0 + 2 * HOUR), set(),
            "until the two hours are up, when it is left for a person")

# A download that stops reading as refused and then reads so again keeps its verdict.
start_over()
download = wonders(1)
look("series")
SONARR.queue[0]["trackedDownloadState"] = "importing"
SONARR.queue[0]["trackedDownloadStatus"] = "ok"
check.equal(look("series", T0 + MINUTE), set(),
            "a download the tool is importing itself is not this module's")
SONARR.queue[0]["trackedDownloadState"] = "importBlocked"
SONARR.queue[0]["trackedDownloadStatus"] = "warning"
look("series", T0 + 2 * MINUTE)
check.equal(len(SONARR.commands), 1,
            "refused, not refused and refused again is still asked for once")

# --- the pass of its own, for the download no list is waiting on -------------------------

start_over()
download = wonders(1)
film("The.Spirited.Away.2001.1080p.BluRay.x264-GRP", ["The Spirited Away"], 2001)
check.equal(blocked_imports.run_pass(), 2, "a pass looks at both tools' queues")
check.equal((len(SONARR.commands), len(RADARR.commands)), (1, 1),
            "and asks each for its import")

start_over()
download = wonders(1)
film("The.Spirited.Away.2001.1080p.BluRay.x264-GRP", ["The Spirited Away"], 2001)
RADARR.down.add("/queue/details")
check.equal(blocked_imports.run_pass(), 1,
            "a tool whose queue cannot be read does not cost the other its pass")

# --- turned off --------------------------------------------------------------------------

start_over()
download = wonders(1)
config.BLOCKED_IMPORT_PASS_SECONDS = 0
check.equal(look("series"), set(), "turned off, a refused download is left as the tool left it")
check.equal(blocked_imports.run_pass(), 0, "by a pass too")
check.equal(SONARR.commands, [], "and the tool is asked for nothing")
found = (queue_details.assess_now("series") or {}).get("tvdb:432335")
check.equal(found and found.phase, phases.IMPORT_BLOCKED, "so it reads as refused")
config.BLOCKED_IMPORT_PASS_SECONDS = 300

harness.cleanup()
raise SystemExit(check.report())
