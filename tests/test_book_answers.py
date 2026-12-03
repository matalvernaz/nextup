"""Answers given about books from the library: listed back, given for a whole series at once, and deciding a book's pull."""
import harness

harness.setup()

import httpx  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import api, feedback, jellyfin, listenarr, store, taste  # noqa: E402
from app.books import engine, shelves  # noqa: E402

harness.no_book_ratings()
check = harness.Check("book answers")
store.init()

USER = jellyfin.User("listener-id", "Listener")
OTHER = jellyfin.User("other-id", "Other")

# The rebuilds a mark starts are about other tests; here they are only counted.
rebuilds: list[str] = []
owed: list[str] = []
shelves.rebuild_after_mark = lambda user: rebuilds.append(user.key)
shelves.playlist_owed = lambda user: owed.append(user.key)

# What Jellyfin knows about each library book, for the details kept with a mark.
LIBRARY = {
    f"book-{n}": {"Id": f"book-{n}", "Name": f"Saga {n}",
                  "People": [{"Type": "Author", "Name": "S. Teller"}],
                  "ProviderIds": {"Audible": f"B0SAGA{n}"}}
    for n in range(1, 10)
}
reads: list[list[str]] = []
real_items_by_id = jellyfin.items_by_id


def items_by_id(item_ids, user_id, fields):
    reads.append(list(item_ids))
    return [dict(LIBRARY[item_id]) for item_id in item_ids if item_id in LIBRARY]


jellyfin.items_by_id = items_by_id
jellyfin.item_with_path = lambda item_id, user_id: dict(LIBRARY.get(item_id) or {}) or None


def active(user):
    return {mark.item_key: mark.state() for mark in taste.marks(user.key, "book")
            if mark.active}


app = FastAPI()
app.include_router(api.router)
callers = {"who": USER}
app.dependency_overrides[api.caller] = lambda: callers["who"]
client = TestClient(app, raise_server_exceptions=False)


def body_of(response) -> dict:
    """A route's JSON, or nothing: a crashed route is a failed check, not a crashed test."""
    try:
        found = response.json()
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


# --- an answer decides how hard a book pulls ---------------------------------------
def book(rating=None, *, played=True, percent=None):
    data = {"Played": played}
    if rating is not None:
        data["Rating"] = rating
    if percent is not None:
        data["PlayedPercentage"] = percent
    return {"Id": "x", "UserData": data}


def answer(opinion, had=True):
    return taste.Mark("book", "x", taste.OWNED, opinion, had)


check.equal(engine._pull(book(9), 1.0, USER, None), 1.5,
            "a book rated nine and not answered pulls like a nine")
check.equal(engine._pull(book(9), 1.0, USER, answer("")), taste.HAD_WEIGHT,
            "answered not sure, it pulls like a book read and never rated")
check.equal(engine._pull(book(9), 1.0, USER, answer("more")), taste.LIKED_WEIGHT,
            "answered liked it, it pulls like any book liked")
check.equal(engine._pull(book(2), 1.0, USER, answer("more")), taste.LIKED_WEIGHT,
            "and liked it lifts a book once rated two")
check.equal(engine._pull(book(9), 1.0, USER, answer("less")), taste.LESS_WEIGHT,
            "answered didn't like it, it pushes")
check.equal(engine._pull(book(percent=50, played=False), 0.0, USER, answer("")),
            taste.HAD_WEIGHT, "not sure about a book half heard here is not sure")
check.equal(engine._pull(book(9), 1.0, USER, answer("more", had=False)), 1.5,
            "more like this, which says nothing about having read it, never weakens a nine")
check.equal(engine._pull(book(percent=50, played=False), 0.0, USER, None), 0.5,
            "with nothing said, half heard is half")


# And it is what the shelf build hands the taste profile.
weights_seen: list[dict] = []
real_taste = engine._taste


def taste_spy(seeds, weights=None):
    weights_seen.append(dict(weights or {}))
    return real_taste(seeds, weights)


engine._taste = taste_spy
SHELF_LIBRARY = [
    {"Id": "rated-nine", "Name": "Rated Nine", "Overview": "airships over a drowned city",
     "Genres": ["Fantasy"], "People": [{"Type": "Author", "Name": "A. Writer"}],
     "UserData": {"Played": True, "Rating": 9}, "ProviderIds": {}},
    {"Id": "unread", "Name": "Unread", "Overview": "airships over a drowned city",
     "Genres": ["Fantasy"], "People": [{"Type": "Author", "Name": "A. Writer"}],
     "UserData": {"Played": False}, "ProviderIds": {}},
]
jellyfin.books = lambda uid: [dict(row) for row in SHELF_LIBRARY]
engine._seed_sims = lambda seed, **kwargs: []
listenarr.queued_asins = lambda: set()
jellyfin.set_playlist = lambda uid, name, ids: "playlist"
engine.run(USER, update_playlist=False)
check.equal(weights_seen[-1].get("rated-nine"), 1.0,
            "one rating is too few to count, so a book rated nine pulls like any read")
taste.record(USER.key, "book", "rated-nine", taste.OWNED, taste.NO_OPINION, True)
engine.run(USER, update_playlist=False)
check.equal(weights_seen[-1].get("rated-nine"), taste.HAD_WEIGHT,
            "answered not sure, the shelf build takes the answer over the rating")
engine._taste = real_taste
taste.record(USER.key, "book", "rated-nine", taste.OWNED, taste.NO_OPINION, False)


# --- answers, listed back -----------------------------------------------------------
feedback.take(USER, "book", "book-1", taste.OWNED, taste.MORE, True)
feedback.take(USER, "book", "B0CAT", taste.CATALOGUE, taste.LESS, False)
feedback.take(USER, "book", "book-2", taste.OWNED, taste.NO_OPINION, True)
feedback.take(USER, "book", "book-2", taste.OWNED, taste.NO_OPINION, False)

listed = client.get("/api/v1/feedback", params={"medium": "book"})
check.equal(listed.status_code, 200, "the answers are listed")
body = body_of(listed)
rows = {row["itemKey"]: row for row in body.get("marks", [])}
check.equal(set(rows), {"book-1", "B0CAT"},
            "only marks that still say something, not one taken back or another medium's")
check.equal({key: value for key, value in rows["book-1"].items() if key != "revision"},
            {"itemKey": "book-1", "surface": "owned", "opinion": "more", "had": True,
             "asin": "B0SAGA1"},
            "a library book's answer, with the ASIN it carried when it was answered")
check.equal(rows["B0CAT"].get("asin"), "B0CAT", "a suggestion's ASIN is its own key")
check.equal(rows["B0CAT"].get("surface"), "catalogue", "and it says which list it was on")
check.equal(body.get("revision"), taste.revision(USER.key, "book"),
            "with the newest revision, the taken-back one included")
check.equal(body.get("medium"), "book", "and the medium it lists")
callers["who"] = OTHER
check.equal(body_of(client.get("/api/v1/feedback", params={"medium": "book"})).get("marks"),
            [], "one account never sees another's answers")
callers["who"] = USER
nowhere = client.get("/api/v1/feedback", params={"medium": "music"})
check.equal(nowhere.status_code, 400, "a medium nothing can be marked in is refused")
check.that("music" in body_of(nowhere).get("detail", ""), "and says which")


# --- a whole series answered at once ----------------------------------------------
reads.clear()
rebuilds.clear()
owed.clear()
with store.db() as conn:
    events_before = conn.execute("SELECT COUNT(*) FROM feedback_events").fetchone()[0]
series = client.post("/api/v1/feedback/many", json={"medium": "book", "marks": [
    {"itemKey": "book-1", "opinion": "less", "had": True},
    {"itemKey": "book-3", "opinion": "less", "had": True},
    {"itemKey": "book-4", "opinion": "less", "had": True},
]})
check.equal(series.status_code, 200, "several answers are taken at once")
answered = body_of(series).get("marks", [])
check.equal([row.get("itemKey") for row in answered], ["book-1", "book-3", "book-4"],
            "answered in the order they were sent")
check.equal([row.get("previous") for row in answered], [
    {"opinion": "more", "had": True},
    {"opinion": "", "had": False},
    {"opinion": "", "had": False}], "each with what it was before, which is Undo")
check.equal(active(USER).get("book-3"), {"opinion": "less", "had": True},
            "and each is kept")
check.equal(len(reads), 1, "the library books are looked up in one read, not one each")
check.equal(sorted(reads[0]), ["book-1", "book-3", "book-4"], "all of them in it")
kept = {mark.item_key: mark.details for mark in taste.marks(USER.key, "book")}
check.equal(kept["book-4"].get("authors"), ["S. Teller"],
            "each keeps its authors, to be found in another edition")
check.equal(rebuilds, [USER.key], "one rebuild follows, not one per book")
check.equal(owed, [USER.key], "and the playlist is owed a write once")
with store.db() as conn:
    events_after = conn.execute("SELECT COUNT(*) FROM feedback_events").fetchone()[0]
check.equal(events_after - events_before, 3,
            "each is recorded beside the book screen's other outcomes")

# Undo, with one book answered differently on another phone in the meantime.
feedback.take(USER, "book", "book-3", taste.OWNED, taste.MORE, True)
undo = client.post("/api/v1/feedback/many", json={"medium": "book", "marks": [
    {"itemKey": row.get("itemKey"), "ifRevision": row.get("revision"), **(row.get("previous") or {})}
    for row in answered]})
check.equal(undo.status_code, 200, "an Undo of the lot is taken")
undone = {row["itemKey"]: row
          for row in body_of(undo).get("marks", [])}
check.equal(undone.get("book-3", {}).get("changed"), True,
            "the book answered again since is left alone and says so")
check.that("changed again" in undone.get("book-3", {}).get("detail", ""), "in a sentence")
marks_now = active(USER)
check.equal(marks_now.get("book-1"), {"opinion": "more", "had": True},
            "the rest go back to what they were")
check.that("book-4" not in marks_now, "a book with no answer before has none again")
check.equal(marks_now.get("book-3"), {"opinion": "more", "had": True},
            "and the later answer stands")

# A shelf already describing a book saves the read for it.
store.put_shelf(USER.key, {"own": [{"id": "book-7", "title": "Saga 7",
                                    "authors": ["S. Teller"], "asin": "B0SAGA7"}],
                           "discover": []})
reads.clear()
client.post("/api/v1/feedback/many", json={"medium": "book", "marks": [
    {"itemKey": "book-7", "had": True}, {"itemKey": "book-8", "had": True}]})
check.equal(reads, [["book-8"]], "a book on this account's own shelf is not read again")


# --- refused whole -------------------------------------------------------------------
def refused(marks, what, words):
    before = active(USER)
    sent = client.post("/api/v1/feedback/many", json={"medium": "book", "marks": marks})
    check.equal(sent.status_code, 400, f"refuses {what}")
    check.that(words in body_of(sent).get("detail", ""), f"and says why: {what}")
    check.equal(active(USER), before, f"writing none of it: {what}")


refused([{"itemKey": "book-5", "opinion": "more", "had": True},
         {"itemKey": "book-6", "opinion": "adore"}],
        "one answer that is not more, less or nothing", "more, less")
refused([{"itemKey": "book-5", "had": True}, {"itemKey": "book-5", "opinion": "less"}],
        "the same book twice", "once per request")
refused([{"itemKey": f"book-x{n}", "had": True} for n in range(feedback.MANY_LIMIT + 1)],
        "more than one request may carry", str(feedback.MANY_LIMIT))
refused([], "nothing at all", "at least one")
refused([{"itemKey": "book-5", "had": "yes"}], "a had that is not true or false", "true or false")
refused([{"itemKey": 5, "had": True}], "an itemKey that is not words", "itemKey")
refused(["book-5"], "a mark that is not an object", "object")
refused([{"itemKey": "book-5", "had": True, "ifRevision": "7"}],
        "an ifRevision that is not a revision", "revision")
check.equal(client.post("/api/v1/feedback/many", json={
    "medium": "music", "marks": [{"itemKey": "song", "opinion": "more"}]}).status_code,
    400, "and a medium nothing can be marked in")


# --- reading several books from Jellyfin at once --------------------------------------
asked: list[httpx.Request] = []


def jellyfin_answers(request: httpx.Request) -> httpx.Response:
    asked.append(request)
    ids = request.url.params.get("ids", "").split(",")
    return httpx.Response(200, json={"Items": [{"Id": item_id} for item_id in ids],
                                     "TotalRecordCount": len(ids)})


def fake_client(transport):
    return lambda timeout=None: httpx.Client(
        base_url="http://jellyfin.invalid", transport=httpx.MockTransport(transport))


real_client = jellyfin._client
jellyfin._client = fake_client(jellyfin_answers)
many_ids = [f"id-{n:03d}" for n in range(150)]
got = real_items_by_id(many_ids, "listener-id", "People,ProviderIds")
check.equal(len(asked), 2, "a hundred and fifty books are two reads")
check.equal(len(asked[0].url.params["ids"].split(",")), 100, "of at most a hundred each")
check.equal(asked[0].url.params.get("fields"), "People,ProviderIds", "asking for the fields")
check.equal(asked[0].url.params.get("userId"), "listener-id", "as the listener")
check.equal(sorted(item["Id"] for item in got), many_ids, "and every book comes back")


def jellyfin_down(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


jellyfin._client = fake_client(jellyfin_down)
check.raises(jellyfin.JellyfinUnavailable,
             lambda: real_items_by_id(["id-1"], "listener-id", "People"),
             "Jellyfin not answering is said, not taken for no such book")
jellyfin._client = real_client

harness.cleanup()
raise SystemExit(check.report())
