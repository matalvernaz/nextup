"""A direct book request is evidence about one admission, not a whole ASIN."""
from dataclasses import replace
import unittest
from unittest.mock import Mock, patch

import harness

DB = harness.setup(BOOK_DAILY_CAP="100", APPROVALS="on", JELLYFIN_USER="Reader",
                   LISTENARR_URL="http://listenarr.invalid", LOG_LEVEL="WARNING")

from fastapi.testclient import TestClient  # noqa: E402
from app import (api, config, held, imports, jellyfin, listenarr, main, media,  # noqa: E402
                 notices, sessions, store, wants)
from app.books import store as books, shelves, stamp, wants as book_wants  # noqa: E402

LEGACY_INSERT = ("INSERT INTO requests(user_key, medium, item_key, unit, requested_at) "
                 "VALUES ('reader', 'book', ?, 'book', 123)")

READER = jellyfin.User("reader", "Reader")
OTHER = jellyfin.User("other", "Other")
SITE = "https://books.invalid"
TOKEN = {"X-Emby-Token": "reader-token"}
BOOKS = media.Medium("book", "Books", ("book", "series"), 100, ("books",))

media.get = lambda medium: BOOKS if medium == "book" else None
media.available = lambda: {"book": BOOKS}
jellyfin.user = lambda name: READER if name == READER.name else OTHER
jellyfin.user_from_token = lambda token: READER if token == "reader-token" else OTHER
jellyfin.credential_rejected = lambda force=True: False
jellyfin.library_ids = lambda medium: ["books"] if medium == "book" else []
shelves.owned_index = lambda user: (set(), {})
shelves.forget_asin = lambda asin: None
listenarr.add = lambda asin, **kw: listenarr.AddResult(True, "Accepted", 1)
listenarr.enqueue_search = lambda book_id: True
listenarr.find_by_asin = lambda asin: None
listenarr.unmonitor = lambda asin: True
held.notify = lambda *args, **kwargs: None
held.who_approves = lambda: "A keyholder"
notices.settled = Mock()
notices.arrived = Mock()


def tearDownModule():
    harness.cleanup()


def receipt(asin, user=READER):
    return store.get(user.key, "book", asin)["direct_book_request_id"]


class DirectBookRequests(unittest.TestCase):
    def setUp(self):
        config.DB_PATH = f"{DB}-{self._testMethodName}.db"
        store.init()
        config.PAGES_URL = SITE
        config.TRUST_PROXY_AUTH_HEADER = False
        self.client = TestClient(main.app, base_url=SITE, follow_redirects=False)
        self.addCleanup(self.client.close)

    def ask(self, asin, **extra):
        return self.client.post("/api/v1/want", headers=TOKEN, json={
            "medium": "book", "itemKey": asin, "title": asin, **extra})

    def test_schema_upgrade_and_insert_only(self):
        # The original schema predates the receipt column. Writers that
        # predate it must keep working even after a second startup.
        config.DB_PATH = f"{DB}-upgrade.db"
        with store.db() as conn:
            conn.executescript(store.SCHEMA)
            conn.execute(LEGACY_INSERT, ("BEFORE",))
        store.init()
        store.init()
        with store.db() as conn:
            conn.execute(LEGACY_INSERT, ("AFTER",))
        for key in ("BEFORE", "AFTER"):
            self.assertFalse(books.record_request(READER.key, key, "Repeat", direct_book=True))
            self.assertEqual(receipt(key), "")
            self.assertIsNone(books.capture_direct_request(READER.key, key))
        self.assertFalse(books.still_direct_request(None))
        books.record_request(READER.key, "DUP", "First", direct_book=True)
        first = books.capture_direct_request(READER.key, "DUP")
        store.init()
        self.assertFalse(books.record_request(READER.key, "DUP", "Again", direct_book=True))
        self.assertTrue(books.still_direct_request(first))
        for key, medium, unit, flags in (
                ("MOVIE", "movie", "movie", {}), ("SERIES", "book", "series", {}),
                ("APPROVED", "book", "book", {"allowance": store.APPROVED_POOL}),
                ("PROVISIONAL", "book", "book", {"provisional": True})):
            store.record(READER.key, medium, key, unit, "Title", "", 1, "",
                         direct_book=True, **flags)
            self.assertEqual(store.get(READER.key, medium, key)["direct_book_request_id"], "")

    def test_same_timestamp_cancel_reask_and_reopen(self):
        with patch("app.store.time.time", return_value=1800000000):
            self.assertEqual(self.ask("AGAIN").status_code, 200)
            first = books.capture_direct_request(READER.key, "AGAIN")
            self.assertTrue(books.still_direct_request(first))
            self.assertTrue(book_wants.cancel(READER, "AGAIN")[0])
            self.assertFalse(books.still_direct_request(first))
            self.assertEqual(self.ask("AGAIN").status_code, 200)
            second = books.capture_direct_request(READER.key, "AGAIN")
            self.assertFalse(books.still_direct_request(first))
            self.assertTrue(books.still_direct_request(second))
            self.assertNotEqual(first, second)
            books.fulfil_requests(READER.key, {"AGAIN"})
            self.assertFalse(books.still_direct_request(second))
            self.assertIsNone(books.capture_direct_request(READER.key, "AGAIN"))
            self.assertEqual(self.ask("AGAIN").status_code, 200)
            self.assertNotEqual(receipt("AGAIN"), second.generation)
            self.assertFalse(books.still_direct_request(second))
            self.assertIsNotNone(books.capture_direct_request(READER.key, "AGAIN"))

    def test_receipt_is_bound_to_user_book_and_outstanding_row(self):
        for user, asin in ((READER, "ABC"), (OTHER, "ABC"), (READER, "ABD")):
            books.record_request(user.key, asin, "Title", direct_book=True)
        captured = books.capture_direct_request(READER.key, "ABC")
        self.assertFalse(books.still_direct_request(replace(captured, user_key=OTHER.key)))
        self.assertFalse(books.still_direct_request(replace(captured, asin="ABD")))
        for change in ("provisional=1", "provisional=0, unit='series'",
                       "unit='book', direct_book_request_id='invalid'"):
            with store.db() as conn:
                conn.execute(f"UPDATE requests SET {change} WHERE item_key='ABC'")
            self.assertFalse(books.still_direct_request(captured))
            self.assertIsNone(books.capture_direct_request(READER.key, "ABC"))
        self.assertFalse(books.still_direct_request(replace(captured, generation="invalid")))

    def test_rekey_clears_receipts_even_on_collision(self):
        for key, asin in (("old", "MOVE"), ("old", "COLLIDE"), ("new", "COLLIDE")):
            books.record_request(key, asin, key, direct_book=True)
        store.rekey_users({"old": "new"})
        for asin in ("MOVE", "COLLIDE"):
            row = store.get("new", "book", asin)
            self.assertEqual(row["title"], "old")
            self.assertEqual(row["direct_book_request_id"], "")

    def test_both_forms_use_the_actual_identity_source(self):
        for form in ("/books/want", "/want"):
            for i, (source, headers, expected) in enumerate((
                ("fallback", {"Origin": SITE}, False),
                ("session", {"Origin": SITE}, True),
                ("proxy", {"Origin": SITE + ":443"}, True),
                ("session", {"Referer": SITE + "/books?q=river"}, True),
                ("proxy", {}, False),
                ("session", {}, False),
                ("session", {"Origin": "null", "Referer": SITE}, False),
                ("proxy", {"Origin": SITE, "Referer": SITE + ":444/books"}, False),
                ("session", {"Origin": SITE + "/path"}, False),
                ("session", {"Origin": SITE.replace("https", "http")}, False),
                ("proxy", {"Origin": SITE, "X-Forwarded-Port": "81"}, False),
                ("session", {"Origin": SITE + ":bad"}, False),
            )):
                with self.subTest(form=form, source=source, headers=headers):
                    self.client.cookies.clear()
                    config.TRUST_PROXY_AUTH_HEADER = source == "proxy"
                    if source == "session":
                        self.client.cookies.set(sessions.COOKIE_NAME,
                                                sessions.issue("reader-token", READER.id))
                    else:
                        headers[config.AUTH_USER_HEADER] = READER.name
                    key = f"{form}-{i}"
                    data = {"medium": "book", "item_key": key, "asin": key, "title": key,
                            "direct_book": "true", "direct_book_request_id": "submitted"}
                    response = self.client.post(form, data=data, headers=headers)
                    self.assertEqual(response.status_code, 303)
                    self.assertEqual(bool(receipt(key)), expected)
                    self.assertNotEqual(receipt(key), "submitted")
                    if expected:
                        self.assertNotIn(receipt(key), response.headers["location"])

    def test_ipv6_form_requires_the_entire_authority_to_match(self):
        site = "https://[::1]"
        config.PAGES_URL = site
        client = TestClient(main.app, base_url=site, follow_redirects=False)
        self.addCleanup(client.close)
        client.cookies.set(sessions.COOKIE_NAME, sessions.issue("reader-token", READER.id))
        self.assertIsNone(main._page_origin(site + "junk", bare=True))
        for key, referer, expected in (("IPV6", site + "/books", True),
                                       ("PORT", site + ":443/books", True),
                                       ("SUFFIX", site + "junk/books", False)):
            with self.subTest(referer=referer):
                result = client.post("/books/want", data={"asin": key},
                                     headers={"Origin": site, "Referer": referer})
                self.assertEqual(result.status_code, 303)
                self.assertEqual(bool(receipt(key)), expected)

    def test_origin_and_identity_are_resolved_once(self):
        self.client.cookies.set(sessions.COOKIE_NAME, sessions.issue("reader-token", READER.id))
        config.PAGES_URL = ""
        with patch.object(jellyfin, "user_from_token", return_value=READER) as resolve:
            self.client.post("/books/want", data={"asin": "SELF"}, headers={"Origin": SITE})
            resolve.assert_called_once_with("reader-token")
        self.assertTrue(receipt("SELF"))
        self.client.post("/books/want", data={"asin": "DOUBLE"},
                         headers=[("Origin", SITE), ("Origin", SITE)])
        self.assertFalse(receipt("DOUBLE"))
        refused = self.client.post("/books/want", data={"asin": "ELSEWHERE"},
                                   headers={"Origin": "https://other.invalid"})
        self.assertEqual(refused.status_code, 403)
        self.assertIsNone(store.get(READER.key, "book", "ELSEWHERE"))
        config.TRUST_PROXY_AUTH_HEADER = True
        proxy = {"Origin": SITE, config.AUTH_USER_HEADER: OTHER.name}
        self.client.post("/books/want", data={"asin": "UNSURE"}, headers=proxy)
        self.assertFalse(receipt("UNSURE", OTHER))
        config.PAGES_URL = SITE
        self.client.post("/books/want", data={"asin": "PROXY"}, headers=proxy)
        self.assertTrue(receipt("PROXY", OTHER))
        self.assertIsNone(store.get(READER.key, "book", "PROXY"))
        with patch.object(config, "PAGES_URL", "https://other.invalid"):
            self.client.post("/books/want", data={"asin": "CONFLICT"}, headers=proxy)
            self.assertFalse(receipt("CONFLICT", OTHER))

    def test_token_routes_and_private_outputs(self):
        with self.assertLogs("nextup", level="INFO") as logs:
            for path, key in (("/api/v1", "API"), ("/nextup/api/v1", "PREFIX"),
                              ("/nextread/api/v1", "LEGACY")):
                response = self.client.post(path + "/want", headers=TOKEN, json={
                    "medium": "book", "itemKey": key, "asin": key, "unit": "book",
                    "title": key, "direct_book_request_id": "submitted"})
                self.assertEqual(response.status_code, 200)
                value = receipt(key)
                self.assertTrue(value)
                self.assertNotEqual(value, "submitted")
                self.assertNotIn(value, response.text)
            with patch.object(api.acquisition, "enrich", side_effect=lambda rows, **kw: rows), \
                    patch.object(api.queue_details, "enrich", side_effect=lambda rows: rows):
                listed = self.client.get("/api/v1/requests?medium=book", headers=TOKEN)
                page = self.client.get("/")
            self.assertEqual(page.status_code, 200)
            self.assertIn("LEGACY", page.text)
            self.assertNotIn(value, page.text)
            self.assertEqual(listed.status_code, 200)
            self.assertIn("LEGACY", listed.text)
            with patch.object(stamp, "soon") as soon:
                book_wants.states(READER.key, ({"LEGACY"}, {}))
        self.assertNotIn(value, listed.text)
        self.assertNotIn(value, repr(soon.call_args))
        self.assertNotIn(value, repr(notices.arrived.call_args))
        self.assertTrue(notices.arrived.called)
        backfill = store.fulfilled_book_requests()
        self.assertEqual([row["item_key"] for row in backfill], ["LEGACY"])
        self.assertNotIn(value, repr(backfill))
        self.assertNotIn(value, repr(logs.output))
        self.assertNotIn("direct_book_request_id", listed.text)
        self.assertEqual(soon.call_args.args[0][0]["asin"], "LEGACY")
        self.assertEqual(self.ask("UNSUPPORTED", unit="unknown").status_code, 200)
        self.assertFalse(receipt("UNSUPPORTED"))

    def test_proxy_transport_must_agree_with_pages_url(self):
        config.TRUST_PROXY_AUTH_HEADER = True
        headers = {config.AUTH_USER_HEADER: READER.name, "Origin": SITE,
                   "X-Forwarded-Proto": "https", "X-Forwarded-Host": "books.invalid",
                   "X-Forwarded-Port": "443"}
        proxy = TestClient(main.app, base_url="http://books.invalid", follow_redirects=False)
        self.addCleanup(proxy.close)
        proxy.post("/books/want", data={"asin": "TLS"}, headers=headers)
        self.assertTrue(receipt("TLS"))
        headers["X-Forwarded-Proto"] = "http"
        proxy.post("/books/want", data={"asin": "MISMATCH"}, headers=headers)
        self.assertFalse(receipt("MISMATCH"))

    def test_imports_corrections_and_repeat_order(self):
        def imported(asin):
            return {"medium": "book", "unit": "book", "itemKey": asin,
                    "title": "Title", "direct_book": True, "direct_book_request_id": "submitted"}

        self.assertEqual(imports._ask_one("list", READER, "book",
                                         {"hit": imported("IMPORTED")})[0], imports.ASKED)
        self.ask("IMPORTED")
        self.assertFalse(receipt("IMPORTED"))
        self.ask("TAPPED")
        original = receipt("TAPPED")
        self.assertTrue(original)
        imports._ask_one("list", READER, "book", {"hit": imported("TAPPED")})
        self.assertEqual(receipt("TAPPED"), original)
        self.assertEqual(store.spent_today(READER.key, "book", 0), 2)
        wants.want(READER, "book", "BOTH", imported=True, direct_book=True)
        self.assertFalse(receipt("BOTH"))
        store.queue_rows(READER.key, "book", "list", [(2, "Book", imported("QUEUED"))])
        self.assertEqual(imports._release_for(READER), 1)
        self.assertFalse(receipt("QUEUED"))
        store.put_import("list", READER.key, "book", imports.READY, 1,
                         {"filename": "books.csv", "medium": "book", "unit": "book"})
        store.put_import_row("list", {"line": 1, "state": imports.MISSING, "title": "Book"})
        self.client.cookies.set(sessions.COOKIE_NAME, sessions.issue("reader-token", READER.id))
        self.client.post("/want", headers={"Origin": SITE}, data={
            "medium": "book", "unit": "book", "item_key": "CORRECTED", "title": "Title",
            "import_id": "list", "import_line": 1})
        self.assertFalse(receipt("CORRECTED"))

    def test_admission_and_household_are_separate(self):
        with patch.object(shelves, "owned_index", return_value=({"OWNED"}, {})):
            self.assertEqual(self.ask("OWNED").json()["state"], "in_library")
        with patch.object(listenarr, "add", return_value=listenarr.AddResult(False, "No", None)):
            self.assertEqual(self.ask("REFUSED").status_code, 409)
        for key in ("OWNED", "REFUSED"):
            self.assertIsNone(store.get(READER.key, "book", key))
        store.set_cap(OTHER.key, "book", 0)
        result = book_wants.want(OTHER, "SHARED", over_limit=True, direct_book=True)
        self.assertEqual(result[0], held.WAITING_FOR_APPROVAL)
        self.assertIsNone(store.get(OTHER.key, "book", "SHARED"))
        self.ask("SHARED")
        self.assertTrue(receipt("SHARED"))
        self.assertEqual(receipt("SHARED", OTHER), "")
        self.assertEqual(store.get(OTHER.key, "book", "SHARED")["cost"], 0)


if __name__ == "__main__":
    unittest.main()
