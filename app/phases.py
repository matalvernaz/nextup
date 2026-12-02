"""Where a waiting request is, in words: the vocabulary every medium shares.

A request list used to say "on its way" or "being looked for" and nothing
else, so the only way to learn that a download had stopped, failed or found
nothing was to go and look in the acquisition tool. Each medium's own module
works out which phase a request is in (`books.acquisition` from Listenarr,
`queue_details` from Radarr and Sonarr); the sentence for each phase is here,
so a film and a book in the same trouble read the same.

Phases, never a percentage. A number that changes every few seconds is noise
to somebody listening to their list with a screen reader, and stale the
moment it is read; a phase changes when something actually happens.

`notices.check_troubles` tells people about the three phases in `TROUBLE`,
once each.
"""
import sqlite3
from typing import NamedTuple

from . import config, logs, store

log = logs.get("phases")

#: A copy is downloading and has moved recently.
DOWNLOADING = "downloading"
#: A copy is downloading but has made no progress for `config.REQUEST_STALLED_HOURS`.
STALLED = "stalled"
#: Downloaded, and the acquisition tool is adding it to the library.
IMPORTING = "importing"
#: Downloaded, but the acquisition tool refused to add it to the library.
IMPORT_BLOCKED = "import_blocked"
#: The download failed.
FAILED = "failed"
#: In place on disk; Jellyfin has not listed it yet.
WAITING_FOR_LIBRARY = "waiting_for_library"
#: Nothing usable found by the searches so far.
NOTHING_FOUND = "nothing_found"
#: Not out yet, so nothing is searched for.
NOT_RELEASED = "not_released"

#: The phases somebody is told about (`notices.check_troubles`): each is
#: something gone wrong that the list would otherwise only show if opened.
TROUBLE = (FAILED, IMPORT_BLOCKED, STALLED)


class Assessment(NamedTuple):
    """One waiting request's phase, and what its list row says about it.

    `sentence` is empty where the phase has nothing worth adding to the
    request's own state. `download` names the download the phase is about,
    tool and id, where it is about one.
    """

    phase: str
    sentence: str
    download: str = ""


def stalled(unmoved_since: float | None, now: float) -> bool:
    """Whether a download standing still since `unmoved_since` counts as stuck."""
    hours = config.REQUEST_STALLED_HOURS
    return (bool(hours) and unmoved_since is not None
            and now - unmoved_since >= hours * 3600)


def unmoved_since(amounts: dict[str, int], now: float) -> dict[str, float]:
    """Since when each download in flight has stood still (`store.observe_downloads`).

    Nothing where the database cannot say, which reads as still moving. A
    request's phase is optional detail, and a database hiccup here must not
    take the rest of its explanation with it.
    """
    if not amounts:
        return {}
    try:
        return store.observe_downloads(amounts, now)
    except sqlite3.Error as exc:
        log.warning("download progress not recorded (%s); nothing is called stuck",
                    exc)
        return {}


def stalled_hours() -> str:
    """How long a stuck download has stood still, as a sentence says it."""
    hours = config.REQUEST_STALLED_HOURS
    return f"{hours} {'hour' if hours == 1 else 'hours'}"


def stalled_sentence() -> str:
    return ("A copy was found, but its download has made no progress in over "
            f"{stalled_hours()}.")


#: What the list says in each phase, for a medium with no wording of its own:
#: films, and the phases books had no sentence for. Series speak of their
#: episodes (`queue_details`), and books keep the wording that predates this
#: (`books.acquisition`).
SENTENCES = {
    DOWNLOADING: "A copy was found and is downloading.",
    IMPORTING: "Downloaded. It is being added to the library.",
    IMPORT_BLOCKED: ("The download finished but could not be added to the "
                     "library. A keyholder needs to check this download."),
    FAILED: "The download failed. It has not reached the library.",
    WAITING_FOR_LIBRARY: "Downloaded. Waiting for it to appear in the library.",
    NOTHING_FOUND: ("No usable copy found yet. A new release is picked up as "
                    "soon as one appears."),
    NOT_RELEASED: "Not released yet.",
}


def assessed(phase: str, sentence: str | None = None,
             download: str = "") -> Assessment:
    """This phase, with its usual sentence unless one is given."""
    if sentence is None:
        sentence = stalled_sentence() if phase == STALLED else SENTENCES.get(phase, "")
    return Assessment(phase, sentence, download)
