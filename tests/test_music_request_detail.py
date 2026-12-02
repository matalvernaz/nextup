"""A waiting song says why it is waiting, not "0 of 1 tracks".

2026-12-02: a song nobody had was listed as "0 of 1 tracks." EchoFin says the
track counts where a request has them and buskarr's own sentence otherwise, and
every song had counts, so "No provider has it yet. Next search in 14 days."
never reached whoever asked. Counts now come only with an album or an artist,
which arrive a track at a time and whose sentence is the count anyway.
"""
import harness

harness.setup(JELLYFIN_USER="")

from app import media, wants  # noqa: E402

check = harness.Check("music request detail")


def described(reported, unit="track"):
    row = {"item_key": "mb:1", "medium": media.MUSIC, "unit": unit, "title": "A Song",
           "year": "", "requested_at": 0.0, "image_url": "", "overview": ""}
    return wants._described(row, wants.STILL_LOOKING, {}, reported)


song = described({"state": "unavailable", "have": 0, "total": 1,
                  "message": "No provider has it yet. Next search in 14 days."})
check.equal(song.get("detail"), "No provider has it yet. Next search in 14 days.",
            "a song says buskarr's sentence")
check.equal([key for key in ("tracksInLibrary", "tracksTotal") if key in song], [],
            "and no count for a client to say in its place")

album = described({"state": "pending", "have": 3, "total": 12,
                   "message": "3 of 12 tracks in the library."}, unit="album")
check.equal((album.get("tracksInLibrary"), album.get("tracksTotal"), album.get("detail")),
            (3, 12, "3 of 12 tracks in the library."),
            "an album keeps its counts, which are what its sentence says")

queued = described({"state": "queued", "have": 0, "total": None, "message": "Queued."},
                   unit="album")
check.equal((queued.get("detail"), "tracksTotal" in queued), ("Queued.", False),
            "an album not counted yet says so, with no count")

harness.cleanup()
raise SystemExit(check.report())
