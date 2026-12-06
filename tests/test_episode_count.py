"""What "how many episodes of this are here" counts, and what it leaves out.

This number exists to be compared with Sonarr's aired total, and Sonarr's
aired total counts no specials at all. Counting them here made a whole-series
request close while episodes somebody had asked for were still missing: six
series on the deployment this was found on hold specials, one of them
thirty-three, and each of those is a free episode towards a total that never
included them.

It also counts every episode in a file that holds several. Jellyfin lists such
a file as one item and Sonarr counts each episode in it, so counting items left
a finished series short of its total for good: Friends, every one of its 236
episodes in the library in 234 files, waited two months as "234 of 236".
"""
import time

import httpx

import harness

harness.setup()

from app import jellyfin, media, sonarr  # noqa: E402

check = harness.Check("episode count")


class Response:
    def __init__(self, body, error=None):
        self.body = body
        self.error = error

    def raise_for_status(self):
        if self.error:
            raise self.error
        return self

    def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


def ordinary(season, number):
    """One episode in a file of its own, as Jellyfin lists it.

    It carries no `IndexNumberEnd` at all, not an empty one (read off the live
    server, 2026-12-06: "Door-to-Door", Beavis and Butt-Head S01E01).
    """
    return {"Name": f"Episode {number}", "Type": "Episode",
            "IndexNumber": number, "ParentIndexNumber": season,
            "LocationType": "FileSystem", "MediaType": "Video"}


def sharing(season, first, last):
    """One file holding the episodes `first` to `last`, as Jellyfin lists it.

    One item, numbered for its first episode and carrying the number of its
    last (the live server's "S09E13-E14 - Copy Machine + Holding" is
    `IndexNumber` 13, `IndexNumberEnd` 14, and a Dexter's Laboratory file of
    three shorts is 1 and 3).
    """
    return dict(ordinary(season, first), IndexNumberEnd=last)


class Client:
    """Answers as Jellyfin does, and records what it was asked.

    A `limit=0` read answers with no items and the total; a listing answers
    with the items, a page at a time. Tests of this module must fail if the
    code reads a total as a count of episodes: with a file of two in the
    library the total is one short, which is the whole defect.
    """

    def __init__(self, total, specials, episodes=None):
        self.total = total
        self.specials = specials
        if episodes is None and isinstance(total, int) and isinstance(specials, int):
            # Nothing said about the files: every episode has its own.
            episodes = ([ordinary(1, number + 1)
                         for number in range(max(0, total - specials))]
                        + [ordinary(0, number + 1) for number in range(specials)])
        self.episodes = episodes
        self.asked = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def get(self, path, params=None):
        params = params or {}
        if path.startswith("/Shows/"):
            self.asked.append((path, params.get("season")))
            return self._total(self.specials)
        if params.get("limit") == 0:
            self.asked.append((path, None))
            return self._total(self.total)
        self.asked.append((path, "listing"))
        if isinstance(self.episodes, Response):
            return self.episodes
        start = params.get("startIndex", 0)
        page = self.episodes[start:start + params["limit"]]
        return Response({"Items": page, "TotalRecordCount": len(self.episodes),
                         "StartIndex": start})

    @staticmethod
    def _total(answer):
        if isinstance(answer, Response):
            return answer
        return Response({"Items": [], "TotalRecordCount": answer, "StartIndex": 0})


def use(total, specials, episodes=None, forget=True):
    """Put a fake Jellyfin in place. A new one starts with nothing remembered."""
    client = Client(total, specials, episodes)
    jellyfin._client = lambda: client
    if forget:
        jellyfin._shared_files.clear()
    return client


LISTING = ("/Items", "listing")

# --- specials do not count towards a total that excludes them ---------------
client = use(total=154, specials=33)
check.equal(jellyfin.episode_count("series-1"), 121,
            "the count is what is here minus what Sonarr never counted")
check.equal(client.asked,
            [("/Items", None), ("/Shows/series-1/Episodes", 0), LISTING],
            "asked as two totals, then one listing to see which files hold "
            "more than one episode")

# --- and a series with none of them is unchanged ----------------------------
use(total=136, specials=0)
check.equal(jellyfin.episode_count("series-2"), 136,
            "a series with no specials counts exactly what it holds")

# --- the failure this exists to stop ----------------------------------------
#
# Fairy Tail on the live server: 33 specials in Jellyfin, and Sonarr's aired
# total counts none of them. With specials included the request closes 33
# episodes early; without them it stays open, which is the truth.
AIRED_TOTAL = 175
use(total=175, specials=33)
count = jellyfin.episode_count("series-3")
check.that(count is not None and count < AIRED_TOTAL,
           "a series still missing episodes does not reach Sonarr's total "
           "just because specials made up the difference")
progress = sonarr.AcquisitionProgress(AIRED_TOTAL, 0)
check.that(not (count is not None and progress.episodes_total is not None
                and count >= progress.episodes_total),
           "so the whole-series request stays open")

# --- unknown stays unknown, on either half ----------------------------------
#
# Zero is a real answer and unknown is not. Reporting the undiscounted total
# when the discount cannot be had would be the very over-count above.
use(total=Response(None, error=httpx.ConnectError("no route")), specials=0)
check.equal(jellyfin.episode_count("series-4"), None,
            "a total that cannot be had is unknown, not zero")

use(total=154, specials=Response(None, error=httpx.ConnectError("no route")))
check.equal(jellyfin.episode_count("series-5"), None,
            "and so is a total whose specials cannot be counted")

use(total=154, specials=Response({"TotalRecordCount": "many"}))
check.equal(jellyfin.episode_count("series-6"), None,
            "a count that is not a number is not a count")

client = use(total=10, specials=99)
check.equal(jellyfin.episode_count("series-7"), 0,
            "and nothing ever counts below zero, however the two disagree")
check.that(LISTING not in client.asked,
           "with no aired-season file there is nothing to list")

client = use(total=10, specials=0)
check.equal(jellyfin.episode_count(""), None,
            "a series Jellyfin has no item for is not asked about at all")
check.equal(client.asked, [], "not even for a total")

# --- a file of two episodes is two episodes ---------------------------------
#
# Friends on the live server, 2026-12-06: Sonarr holds all 236 aired episodes,
# in 234 files, because two double-length episodes are a file each. Jellyfin's
# total is the 234. The request had waited 63 days on a series that was whole.
FRIENDS_AIRED = 236
friends = ([ordinary(1, number) for number in range(1, 233)]
           + [sharing(6, 15, 16), sharing(10, 17, 18)])
use(total=234, specials=0, episodes=friends)
count = jellyfin.episode_count("friends")
check.equal(count, FRIENDS_AIRED,
            "each of the two double-length files counts as its two episodes")
progress = sonarr.AcquisitionProgress(FRIENDS_AIRED, 0)
check.that(count is not None and count >= progress.episodes_total,
           "so a series that is all here reaches Sonarr's total and its "
           "request closes")

# Dexter's Laboratory the same day: three shorts to a file. 81 files, 213
# episodes, of 220 aired. Still short, and now by the right number.
dexter = ([sharing(1, 3 * number + 1, 3 * number + 3) for number in range(66)]
          + [ordinary(2, number) for number in range(1, 16)])
use(total=81, specials=0, episodes=dexter)
count = jellyfin.episode_count("dexter")
check.equal(count, 213, "a file of three shorts counts as three episodes")
check.that(count < 220, "and a series still missing seven stays short of 220")

# The same count is what the request list is given, by the series' TVDB id.
use(total=234, specials=0, episodes=friends)
media.owned = lambda: jellyfin.Owned(series_item_ids={"79168": "friends"})
check.equal(media.episode_counts({"79168"}), {"79168": FRIENDS_AIRED},
            "the request list reads episodes, not files")

# --- a special holding two is still discounted whole ------------------------
ten_and_a_double_special = ([ordinary(1, number) for number in range(1, 11)]
                            + [sharing(0, 1, 2)])
use(total=11, specials=1, episodes=ten_and_a_double_special)
check.equal(jellyfin.episode_count("special-of-two"), 10,
            "a special's second half is no more an aired episode than its first")

# --- a span that cannot be right is one episode -----------------------------
#
# Believing a file name read wrong would count episodes that are not here,
# and that closes a request early. One file is always at least one episode.
MOST = jellyfin.MOST_EPISODES_IN_ONE_FILE


def counted(episodes):
    """The count for a library of just these files. A crash is a wrong answer too."""
    use(total=len(episodes), specials=0, episodes=episodes)
    try:
        return jellyfin.episode_count("a-few-files")
    except Exception as exc:  # so that it reads as a failed check, not a lost run
        return exc


check.equal(counted([sharing(1, 1, MOST)]), MOST,
            "the longest span believed is counted in full")
check.equal(counted([sharing(1, 1, MOST + 1)]), 1,
            "one episode longer than that is a file name read wrong")
check.equal(counted([sharing(1, 14, 13)]), 1,
            "a span that ends before it starts is one episode")
check.equal(counted([sharing(1, 7, 7)]), 1,
            "a span of one is one episode")
check.equal(counted([sharing(1, 1, "3")]), 1,
            "text is not an episode number")
check.equal(counted([dict(sharing(1, 1, 3), IndexNumber=None)]), 1,
            "and a file with no first number has no span")
check.equal(counted([ordinary(1, 1), "not an item"]), 2,
            "something in the listing that is not an item adds nothing")

# --- the episodes are listed only when something has changed ----------------
client = use(total=234, specials=0, episodes=friends)
jellyfin.episode_count("friends")
check.equal(client.asked.count(LISTING), 1, "listed the first time")
check.equal(jellyfin.episode_count("friends"), FRIENDS_AIRED,
            "the same answer the second time")
check.equal(client.asked.count(LISTING), 1,
            "and not listed again while both totals stand still")
check.equal(len(client.asked), 5,
            "the two totals are still asked for every time: they are how a "
            "change is seen")

# Another file arrives, and it holds two: the total moves, so what was kept is
# not believed. Believing it would count the new file as one episode.
client = use(total=235, specials=0, episodes=friends + [sharing(1, 233, 234)],
             forget=False)
check.equal(jellyfin.episode_count("friends"), 238,
            "a new file of two is counted as two at once")
check.equal(client.asked.count(LISTING), 1, "by listing again")

# The same total, but one of its files is now a special and the file of two
# is gone. Only the count of specials shows it.
client = use(total=235, specials=1,
             episodes=friends + [ordinary(0, 1)], forget=False)
check.equal(jellyfin.episode_count("friends"), 236,
            "the same total with a special in it is a different library")
check.equal(client.asked.count(LISTING), 1, "so it is listed again too")

# The one change the totals cannot show: a single episode replaced by a file
# that also holds the next. What is kept is believed for an hour, no longer.
client = use(total=234, specials=0, episodes=friends)
jellyfin.episode_count("friends")
kept = jellyfin._shared_files.get("friends")
check.that(kept is not None, "what the listing found is kept")
if kept is not None:
    left = kept[3] - time.monotonic()
    check.that(jellyfin._SHARED_FILES_SECONDS - 5 < left
               <= jellyfin._SHARED_FILES_SECONDS,
               "and believed for the hour it says")
    jellyfin._shared_files["friends"] = kept[:3] + (time.monotonic() - 1,)
    jellyfin.episode_count("friends")
    check.equal(client.asked.count(LISTING), 2,
                "once that has passed the episodes are listed again")

# One series' files say nothing about another's.
client = use(total=234, specials=0, episodes=friends)
jellyfin.episode_count("friends")
check.equal(jellyfin.episode_count("another-series"), FRIENDS_AIRED,
            "a second series is counted for itself")
check.equal(client.asked.count(LISTING), 2, "from its own listing")

# --- unknown stays unknown here too -----------------------------------------
client = use(total=234, specials=0,
             episodes=Response(None, error=httpx.ConnectError("no route")))
check.equal(jellyfin.episode_count("friends"), None,
            "files that could not be listed are not counted as one episode "
            "each: that is the under-count this exists to stop")
check.that("friends" not in jellyfin._shared_files,
           "and nothing is kept from a listing that failed")
use(total=234, specials=0, episodes=friends, forget=False)
check.equal(jellyfin.episode_count("friends"), FRIENDS_AIRED,
            "so the next read that can list gets the right answer")

use(total=234, specials=0, episodes=Response(ValueError("not JSON")))
check.equal(jellyfin.episode_count("friends"), None,
            "a listing that cannot be read is unknown as well")

# The library moves between the total and the listing: one more file is there
# by the time the episodes are listed.
client = use(total=234, specials=0, episodes=friends + [ordinary(1, 233)])
check.equal(jellyfin.episode_count("friends"), 236,
            "the answer is still given")
check.that("friends" not in jellyfin._shared_files,
           "but a listing that does not match its total is not kept")

# --- a series longer than one page is listed to its end ---------------------
page = jellyfin._PAGE
jellyfin._PAGE = 2
client = use(total=5, specials=0,
             episodes=[ordinary(1, 1), ordinary(1, 2), ordinary(1, 3),
                       ordinary(1, 4), sharing(1, 5, 6)])
check.equal(jellyfin.episode_count("long-series"), 6,
            "a file of two on the last page is still found")
check.equal(client.asked.count(LISTING), 3, "three pages of two were read")
jellyfin._PAGE = page

harness.cleanup()
raise SystemExit(check.report())
