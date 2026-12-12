"""Offline box set diagnostics. No application setup or database fixture."""
from dataclasses import replace
import sys
import unittest
from unittest.mock import patch

from box_set_preview import example
from app.books.box_sets import Entry, Observation, Volume, diagnose


class BoxSets(unittest.TestCase):
    def setUp(self):
        self.ask, self.receipt, self.manifest, self.books = example()
        self.seen = tuple(
            Observation(self.ask.user, "pass-2", v.recording, v.edition.asin,
                        "item-" + v.recording, True, True, 2, (1, 2), "requester")
            for v in self.books)

    def result(self, **changes):
        args = dict(request=self.ask, receipt=self.receipt,
                    contents=self.manifest, candidates=self.books)
        return diagnose(**(args | changes))

    def unknown(self, **changes):
        result = self.result(**changes)
        self.assertEqual(result.members, ())
        self.assertTrue(result.reason)
        self.assertNotIn("Headwaters", result.report())

    def test_order_and_report(self):
        result = self.result()
        self.assertEqual([v.edition.title for v in result.members],
                         ["Headwaters", "Rapids", "The Estuary"])
        self.assertIsNone(result.reason)
        self.assertIn("2. Rapids", result.report())
        self.assertIn("unknown", result.report())
        for value in ("reader", "ask-2", "B000000010"):
            self.assertNotIn(value, result.report())

    def test_request_instance(self):
        # An imported book and a direct ask can have identical ledger rows.
        self.assertTrue(self.result(receipt=self.receipt).members)
        self.unknown(receipt=None)
        self.unknown(receipt=(self.receipt, replace(self.receipt, origin="import")))
        for kind in ("import", "series", "unknown"):
            self.unknown(receipt=replace(self.receipt, origin=kind))
        for field, value in (("user", "other"), ("generation", "ask-1"),
                             ("asin", "B000000011"), ("medium", "movie")):
            with self.subTest(field=field):
                self.unknown(receipt=replace(self.receipt, **{field: value}))
        for state in ("provisional", "held", "declined", "cancelled", "fulfilled"):
            self.unknown(request=replace(self.ask, state=state))
        self.unknown(request=replace(self.ask, generation=""),
                     receipt=replace(self.receipt, generation=""))
        self.unknown(request=replace(self.ask, medium="series"),
                     receipt=replace(self.receipt, medium="series"))

    def test_lossy_list_cannot_prove_the_last_page_is_complete(self):
        self.unknown(contents=list(self.manifest.entries))
        self.unknown(contents=None)
        for difference in (dict(source="series search"), dict(complete=False),
                           dict(complete=1), dict(total=4),
                           dict(total=3.0), dict(entries=self.manifest.entries[:-1])):
            self.unknown(contents=replace(self.manifest, **difference))
        # A different edition of the same recording on a later page.
        extra = replace(self.books[0], edition=replace(
            self.books[0].edition, asin="B000000004"))
        self.unknown(candidates=self.books + (extra,))

    def test_bad_members(self):
        a, b, c = self.manifest.entries
        for entries in ((a, b, b), (a, c, b), (a, replace(b, ordinal=2.5), c),
                        (a, replace(b, recording=a.recording), c),
                        (a, replace(b, title="Book 2.5"), c), (None, b, c)):
            self.unknown(contents=replace(self.manifest, entries=entries))
        for candidates in (None, self.books[:-1], self.books[:2] + (self.books[0],),
                           (None, *self.books[1:]), list(self.books),
                           self.books + (None,), (None,) * 1000):
            self.unknown(candidates=candidates)

    def test_conflicting_set_range(self):
        parent = replace(self.manifest.parent, title="The River Trilogy: Books 1–2")
        self.unknown(contents=replace(self.manifest, parent=parent))

    def test_series_numbers_are_independent_of_playback_order(self):
        entries = tuple(replace(e, series_number=i) for i, e in enumerate(self.manifest.entries, 4))
        parent = replace(self.manifest.parent, title="The River: Books 4–6")
        manifest = replace(self.manifest, parent=parent, entries=entries)
        for label in ("Books 4–6", "books 4-6", "Volumes 4 to 6", "Books #4 through #6"):
            edition = replace(parent, title=f"The River: {label}")
            self.assertEqual(self.result(contents=replace(manifest, parent=edition)).members,
                             self.result().members)
        for label in ("Books 1–3", "Books 4-5", "Books 6–4", "Books 4-6.5",
                      "Volumes 4–6, 8", "Books 4–6 and Books 8–9"):
            with self.subTest(label=label):
                self.unknown(contents=replace(manifest, parent=replace(parent, title=label)))
        # A title alone cannot establish the numbers, even with the right count.
        self.unknown(contents=replace(self.manifest, parent=parent))
        a, b, c = entries
        for number in (None, 4, 6, 5.0, True):
            self.unknown(contents=replace(manifest, entries=(a, replace(b, series_number=number), c)))

    def test_individual_volume_label_must_agree_too(self):
        a, b, c = (replace(e, series_number=i) for i, e in enumerate(self.manifest.entries, 4))
        first, second, third = self.books
        for title in ("Rapids, Book 5", "Rapids, Book 2", "Rapids, Book 5.5"):
            manifest = replace(self.manifest, entries=(a, replace(b, title=title), c))
            books = (first, second, replace(third, edition=replace(third.edition, title=title)))
            result = self.result(contents=manifest, candidates=books)
            self.assertEqual(bool(result.members), title == "Rapids, Book 5")

    def test_distinct_recordings_can_share_a_title(self):
        a, b, c = self.manifest.entries
        entries = (a, replace(b, title=a.title), c)
        books = tuple(replace(v, edition=replace(v.edition, title=a.title))
                      if v.recording == b.recording else v for v in self.books)
        manifest = replace(self.manifest, entries=entries)
        result = self.result(contents=manifest, candidates=books)
        self.assertEqual([v.recording for v in result.members],
                         [a.recording, b.recording, c.recording])
        self.assertEqual([v.edition.asin for v in result.members], [a.asin, b.asin, c.asin])
        self.unknown(contents=manifest, candidates=(books[0], books[1], books[1]))

    def test_unverified_alias_and_ambiguous_recording(self):
        first, second, third = self.books
        alias = replace(first, edition=replace(first.edition, asin="B000000004"))
        self.unknown(candidates=(alias, second, third))
        self.unknown(candidates=(first, alias, third))
        self.unknown(candidates=(replace(first, recording=second.recording), second, third))
        # Swapping two lengths would still give the right combined runtime.
        self.unknown(candidates=(
            replace(first, edition=replace(first.edition, minutes=second.edition.minutes)),
            replace(second, edition=replace(second.edition, minutes=first.edition.minutes)),
            third))

    def test_multiple_readers_and_small_runtime_difference(self):
        parent = replace(self.manifest.parent, narrators=("A. Bell", "Sam Rivers"),
                         minutes=3179)
        entries = tuple(replace(e, minutes=1062) for e in self.manifest.entries)
        books = tuple(replace(v, edition=replace(v.edition, minutes=1062,
                              narrators=("Sam Rivers", "A Bell"))) for v in self.books)
        manifest = replace(self.manifest, parent=parent, entries=entries)
        self.assertEqual(len(self.result(contents=manifest, candidates=books).members), 3)
        # The two runtime limits each matter, even if all the IDs line up.
        self.unknown(contents=replace(manifest, parent=replace(parent, minutes=3175)),
                     candidates=books)
        short = replace(manifest, parent=replace(parent, minutes=64),
                        entries=tuple(replace(e, minutes=20) for e in entries))
        self.unknown(contents=short, candidates=tuple(
            replace(v, edition=replace(v.edition, minutes=20)) for v in books))

    def test_five_spoken_lessons_without_the_reading_practice(self):
        parent = replace(self.manifest.parent, kind="course", minutes=225,
                         title="Language Level 1, Lessons 26 to 30")
        entries = tuple(Entry(i, f"reading-{i}", f"B{i:09}", f"Lesson {25 + i}", minutes)
                        for i, minutes in enumerate((30, 30, 30, 30, 33), 1))
        volumes = tuple(Volume(e.recording, replace(parent, kind="book", asin=e.asin,
                               title=e.title, minutes=e.minutes)) for e in entries)
        manifest = replace(self.manifest, parent=parent, entries=entries, total=5)
        self.unknown(contents=manifest, candidates=volumes)
        # Even a misclassified set fails on the missing 72 minutes.
        self.unknown(contents=replace(manifest, parent=replace(parent, kind="box set")),
                     candidates=volumes)

    def test_different_recording_or_wrong_book(self):
        volume, *rest = self.books
        for difference in (dict(narrators=("Robin Bell", "A Reader")),
                           dict(narrators=()), dict(narrators=("Unknown",)),
                           dict(narrators=("Robin Bell", "ROBIN BELL")),
                           dict(authors=("Sam Fox Jr",)), dict(authors=(None,)),
                           dict(publisher="Graphic Audio LLC"), dict(publisher=""),
                           dict(asin=self.ask.asin), dict(asin=rest[0].edition.asin),
                           dict(language="fr"), dict(region="us"), dict(released=False),
                           dict(kind="lesson"), dict(format="dramatized"),
                           dict(format="abridged"), dict(minutes=90),
                           dict(minutes=True), dict(title="The Estuary, Part One")):
            with self.subTest(difference=difference):
                edited = replace(volume, edition=replace(volume.edition, **difference))
                self.unknown(candidates=(edited, *rest))
        self.unknown(candidates=(replace(volume, recording="alternate"), *rest))

    def test_parent(self):
        for difference in (dict(kind="course"), dict(kind="book"),
                           dict(asin="B000000011"), dict(released=False),
                           dict(publisher="GraphicAudio"), dict(minutes=1300),
                           dict(publisher="ZZZ - Series Advisor Placeholder"),
                           dict(title="River Trilogy (Full-Cast Edition)"),
                           dict(title="x" * 257), dict(released=1)):
            edition = replace(self.manifest.parent, **difference)
            self.unknown(contents=replace(self.manifest, parent=edition))

    def test_simulated_item_checks_never_establish_live_ownership(self):
        result = self.result(observations=self.seen, pass_id="pass-2")
        self.assertTrue(result.simulated_match)
        self.assertIn("Live ownership and playability remain unknown", result.report())
        self.assertFalse(self.result().simulated_match)
        first, *rest = self.seen
        for difference in (dict(user="admin"), dict(pass_id="pass-1"),
                           dict(source="admin"), dict(source="shelf"),
                           dict(item_id=rest[0].item_id), dict(visible=False),
                           dict(playable=False), dict(parts=(1,)), dict(parts=(1, 1)),
                           dict(parts=(True, 2)), dict(playable=1), dict(expected_parts=0),
                           dict(asin=self.ask.asin), dict(recording="different")):
            with self.subTest(difference=difference):
                seen = (replace(first, **difference), *rest)
                self.assertFalse(self.result(observations=seen, pass_id="pass-2").simulated_match)
        for seen in (self.seen[:-1], (), self.seen + (first,)):
            self.assertFalse(self.result(observations=seen, pass_id="pass-2").simulated_match)

    def test_failed_refresh_cannot_reuse_a_previous_success(self):
        self.assertTrue(self.result(observations=self.seen, pass_id="pass-2").simulated_match)
        fresh = tuple(replace(row, pass_id="pass-3") for row in self.seen)
        for seen in (self.seen, None, fresh[:-1], (*fresh[:-1], self.seen[-1]),
                     (*fresh[:-1], replace(fresh[-1], playable=False))):
            result = self.result(observations=seen, pass_id="pass-3")
            self.assertFalse(result.simulated_match)
            self.assertIn("unknown", result.report())

    def test_diagnosis_needs_no_storage_or_network(self):
        with patch("sqlite3.connect", side_effect=AssertionError), \
                patch("socket.socket", side_effect=AssertionError), \
                patch("builtins.open", side_effect=AssertionError):
            self.result(observations=self.seen, pass_id="pass-2").report()
            self.unknown(receipt=None)
        self.assertFalse({"app.store", "app.books.wants", "app.listenarr",
                          "app.jellyfin", "app.main"} & sys.modules.keys())


if __name__ == "__main__":
    unittest.main()
