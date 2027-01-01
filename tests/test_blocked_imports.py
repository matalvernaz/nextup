"""A download refused only for how its release was named is imported without anybody.

2027-01-01: Rebecca asked for "Wonders of the World I Can't See". Sonarr found
all four episodes by the series' id, downloaded them in minutes, and refused
to add them to the library, because the releases were named "The Wonders of
the World I Cant See" and it keeps a leading "The" when it compares names. Her
phone said a keyholder needed to check the download. No keyholder was told,
and the episodes sat there until Matt asked where the show was. Asked whether
NextUp should finish the easy ones without anyone: "yes please".

Which downloads the tool is asked to go through again, and which are left for
a person, is here. What happens after it is asked is in
`test_blocked_import_followup`. Both are answered by the fake tools in
`fake_arr`.
"""
import threading

import harness

harness.setup(
    RADARR_URL="http://radarr.invalid", RADARR_API_KEY="k",
    RADARR_QUALITY_PROFILE_ID="4",
    SONARR_URL="http://sonarr.invalid", SONARR_API_KEY="k",
    SONARR_QUALITY_PROFILE_ID="4",
    REQUEST_NOTICES="on", JELLYFIN_USER="",
)

from app import (blocked_imports, jellyfin, notices, phases,  # noqa: E402
                 queue_details, store)
from fake_arr import (HOUR, MINUTE, RADARR, SONARR, T0, episode, film,  # noqa: E402
                      look, reads_as, start_over, wonders)

check = harness.Check("blocked imports")
store.init()

# --- what counts as the same name ---------------------------------------------------

named = blocked_imports._Named
same = blocked_imports.same_title
check.that(same(named(("The Wonders of the World I Cant See",), ()),
                named(("Wonders of the World I Can't See",), (2023,)), False),
           "a leading The and an apostrophe do not make a different series")
check.that(same(named(("Spirited Away",), (2001,)),
                named(("The Spirited Away",), (2001,)), True),
           "nor does a leading article the title has and the release lacks")
check.that(same(named(("A P Bio",), ()), named(("A.P. Bio",), (2018,)), False),
           "a title that only begins with the letter A is compared whole")
check.that(same(named(("Pokemon",), ()), named(("Pokémon",), (1997,)), False),
           "an accent does not make a different series")
check.that(same(named(("El viatge de Chihiro",), (2002,)),
                named(("Spirited Away", "El viatge de Chihiro"), (2001, 2002)), True),
           "another name the tool has for it is its name too, and so is its second year")
check.that(not same(named(("Wonders of the Sea",), ()),
                    named(("Wonders of the World I Can't See",), (2023,)), False),
           "a different name is a different series")
check.that(not same(named(("The Office",), ()), named(("The Office (US)",), (2005,)), False),
           "a title told apart by its country is not the bare one")
check.that(not same(named(("Wonders of the World I Cant See",), (2019,)),
                    named(("Wonders of the World I Can't See",), (2023,)), False),
           "the same name with another year on it is something else")
check.that(not same(named(("Spirited Away",), ()),
                    named(("Spirited Away",), (2001,)), True),
           "a film's release with no year on it is not vouched for")
check.that(not same(named(("進撃の巨人",), ()), named(("呪術廻戦",), (2020,)), False),
           "two titles with no Latin letters are never the same by both reducing to nothing")

# --- the four episodes, as they were ---------------------------------------------------

downloads = {wonders(number) for number in (1, 2, 3, 4)}
check.equal(look("series"), downloads, "all four are being imported after one look")
check.equal(SONARR.asked_to_import()[:1], [{
    "name": "DownloadedEpisodesScan",
    "path": "/downloads/completed/The.Wonders.of.the.World.I.Cant.See.S01E01.1080p"
            ".WEB.h264-FaiLED",
    "downloadClientId": "nzb1", "importMode": "auto"}],
    "the tool is asked to go through the download's folder itself, as that download, "
    "and to move or copy as it would have")
check.equal([asked.get("downloadClientId") for asked in SONARR.asked_to_import()],
            ["nzb1", "nzb2", "nzb3", "nzb4"], "each download is asked for once")

check.equal(look("series", T0 + MINUTE), downloads,
            "a minute on they are still being imported")
check.equal(len(SONARR.commands), 4, "and nothing is asked for twice")

# What the list and the notices are told meanwhile.
KID = jellyfin.User(id="u-kid", name="Kid", is_admin=False)
delivered: list[dict] = []
jellyfin.notify_user = lambda user_id, payload: (
    delivered.append(payload) or {"Sent": 1, "Failed": 0, "Dropped": 0})


def told() -> list[tuple[str, str]]:
    for thread in threading.enumerate():
        if thread.name == "request-notice":
            thread.join(5)
    said = [(payload["Title"], payload["Body"]) for payload in delivered]
    delivered.clear()
    return said


notices.set_wanted(KID.key, True)
store.record(KID.key, "series", "tvdb:432335", "series",
             "Wonders of the World I Can't See", "2023", 1, "134")
found = (queue_details.assess_now("series") or {}).get("tvdb:432335")
check.equal(found and (found.phase, found.sentence),
            (phases.IMPORTING, "4 episodes are downloaded and being added to the library."),
            "her list says the episodes are being added, not that they were refused")
check.equal(notices.check_troubles(), 0, "no trouble is told")
check.equal(told(), [], "and nothing reaches her phone")

SONARR.finish()
check.equal(look("series", T0 + 5 * MINUTE), set(),
            "once the tool has imported them there is nothing left to finish")
check.equal(blocked_imports._asked, {}, "and nothing about them is remembered")

# --- asked for from a cold start, it is the notice pass that finishes it --------------

start_over()
download = wonders(1)
check.equal(notices.check_troubles(), 0,
            "a refused download first seen by the notice pass is not told as trouble")
check.equal(told(), [], "nothing is said")
check.equal([asked.get("downloadClientId") for asked in SONARR.asked_to_import()], [download],
            "because that same pass asked for its import")

# --- a name that really is different is still a person's to look at -------------------

start_over()
download = wonders(1, release_as="Wonders.of.the.Sea")
SONARR.readings[SONARR.queue[0]["title"]] = reads_as("Wonders of the Sea")
check.equal(look("series"), set(), "a release named for something else is not imported")
check.equal(SONARR.commands, [], "the tool is asked for nothing")
found = (queue_details.assess_now("series") or {}).get("tvdb:432335")
check.equal(found and found.phase, phases.IMPORT_BLOCKED, "it still reads as refused")
check.equal(notices.check_troubles(), 1, "and its asker is told")
check.equal(told(), [("Download needs a look",
                      "Wonders of the World I Can't See: 1 episode finished "
                      "downloading but could not be added to the library. A keyholder "
                      "needs to check it.")],
            "in the words a refused download always had")
before = len(SONARR.asked)
look("series", T0 + MINUTE)
look("series", T0 + HOUR)
check.equal(len(SONARR.asked), before,
            "once left for a person it is not asked about again")

# --- anything else the tool has against a download leaves it alone ---------------------

start_over()
wonders(1)
SONARR.queue[0]["statusMessages"][0]["messages"].append(
    "Found executable file with extension: '.exe'")
check.equal(look("series"), set(), "a download the tool also calls an executable is not imported")
check.equal(SONARR.asked, [], "and the tool is not asked a thing about it")

start_over()
wonders(1)
SONARR.queue[0]["statusMessages"] = [{"title": "x", "messages": [
    "Series title mismatch; automatic import is not possible. Check the download "
    "troubleshooting entry on the wiki for common causes."]}]
check.equal(look("series"), set(),
            "a download the tool never matched to the series by id is not imported")

start_over()
wonders(1)
SONARR.queue[0]["statusMessages"] = []
check.equal(look("series"), set(), "nor one refused with no reason given")

# --- the tool has to say where the download is ------------------------------------------

start_over()
wonders(1)
del SONARR.queue[0]["outputPath"]
check.equal(look("series"), set(),
            "a download the tool gives no folder for is not imported from a guess")
check.equal(SONARR.commands, [], "the tool is asked for nothing")

# --- an answer of the wrong shape is a reason to leave it, never an error ---------------

for field, value in (("seriesId", {"id": 134}), ("seriesId", None), ("seriesId", True),
                     ("statusMessages", "by ID"), ("title", None),
                     ("outputPath", ["/downloads"]), ("outputPath", "")):
    start_over()
    wonders(1)
    SONARR.queue[0][field] = value
    check.equal(look("series"), set(),
                f"a queue entry whose {field} is {value!r} is left alone, and nothing breaks")
start_over()
wonders(1)
SONARR.queue.extend(["not an entry", {"downloadId": {"id": 1}}, None])
check.equal(look("series"), {"nzb1"}, "rubbish beside it in the queue costs a good download nothing")
for reading in ("not a reading", 7, [None], {"parsedEpisodeInfo": "a title"},
                {"parsedEpisodeInfo": {"seriesTitle": 7, "seriesTitleInfo": [1]}}):
    start_over()
    wonders(1)
    SONARR.readings[SONARR.queue[0]["title"]] = reading
    check.equal(look("series"), set(),
                f"a reading of the name that is {reading!r} is left alone, and nothing breaks")
    SONARR.readings[SONARR.queue[0]["title"]] = reads_as("The Wonders of the World I Cant See")
check.equal(SONARR.commands, [], "none of those asked for an import")
start_over()
wonders(1)
series = SONARR.titles.pop(134)
SONARR.titles[134] = ["not", "a", "series"]
check.equal(look("series"), set(), "a series record of the wrong shape is left alone too")
SONARR.titles[134] = series

# --- a pack of two episodes is one import ----------------------------------------------

start_over()
pack = "The.Wonders.of.the.World.I.Cant.See.S01.1080p.WEB.h264-FaiLED"
SONARR.readings[pack] = reads_as("The Wonders of the World I Cant See")
for number in (1, 2):
    SONARR.refuse(134, "pack", pack, episodeId=episode(number))
check.equal(look("series"), {"pack"}, "a season pack is in hand whole")
check.equal([(asked.get("downloadClientId"), asked.get("path"))
             for asked in SONARR.asked_to_import()],
            [("pack", f"/downloads/completed/{pack}")],
            "and its folder is gone through once, whatever the number of episodes in it")

start_over()
SONARR.refuse(134, "pack", pack, episodeId=episode(1))
SONARR.refuse(135, "pack", pack, episodeId=episode(2))
check.equal(look("series"), set(),
            "a download the tool has filed under two series is left for a person")

# --- what an older Sonarr called refused ------------------------------------------------

start_over()
download = wonders(1)
SONARR.queue[0]["trackedDownloadState"] = "importPending"
check.equal(look("series"), {download},
            "a download an older tool left pending with a warning is the same case")

# --- films, from Radarr -----------------------------------------------------------------


start_over()
film("The.Spirited.Away.2001.1080p.BluRay.x264-GRP", ["The Spirited Away"], 2001)
check.equal(look("movie"), {"film1"}, "a film refused for a leading The is imported")
check.equal(RADARR.asked_to_import(), [{
    "name": "DownloadedMoviesScan",
    "path": "/downloads/completed/The.Spirited.Away.2001.1080p.BluRay.x264-GRP",
    "downloadClientId": "film1", "importMode": "auto"}],
    "by Radarr's own command for going through a download")
found = (queue_details.assess_now("movie") or {}).get("tmdb:129")
check.equal(found and (found.phase, found.sentence),
            (phases.IMPORTING, phases.SENTENCES[phases.IMPORTING]),
            "the film's row says it is being added")

start_over()
film("The.Spirited.Away.1080p.BluRay.x264-GRP", ["The Spirited Away"], 0)
check.equal(look("movie"), set(), "a film's release with no year on it is left for a person")

start_over()
film("The.Spirited.Away.2011.1080p.BluRay.x264-GRP", ["The Spirited Away"], 2011)
check.equal(look("movie"), set(), "and so is one dated a year that is not the film's")

check.equal(RADARR.commands, [], "neither asked for an import")

harness.cleanup()
raise SystemExit(check.report())
