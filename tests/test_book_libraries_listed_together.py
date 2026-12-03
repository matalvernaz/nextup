"""The book libraries are listed at the same time, and their books still come back in library order.

Every shelf build starts by listing every audiobook the account can see, and
the three book libraries here were listed one after another: 3.8 to 4.6
seconds on a quiet server. Asked together they took 2.5 to 3.0 (2026-12-03),
since most of a listing is Jellyfin's own database work and it does three side
by side faster than in turn.

The test is a real HTTP server on this machine. In the first part it answers
no listing until all three are waiting at once, so listing them in turn fails
rather than merely running slower. It answers the first library last, so a
listing put together in the order the answers arrived would be out of order.
"""
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("JELLYFIN_TOKEN", "test-token")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tests import harness

DB_PATH = harness.use("book-libraries-listed-together")

harness.discard(DB_PATH)

from app import jellyfin

failures = []


def check(label, got, want):
    if got != want:
        failures.append(f"{label}: got {got!r}, wanted {want!r}")


#: How the pretend Jellyfin behaves: "together", "count" or "outage".
mode = {"name": "together"}
#: Where the three listings of the first part wait for each other.
gathering = threading.Barrier(3, timeout=3)
#: How many listings are being answered at once, and the most there were.
in_flight = {"now": 0, "most": 0}
in_flight_guard = threading.Lock()


class PretendJellyfin(BaseHTTPRequestHandler):
    """Answers each `/Items` listing with one book named after its library."""

    def do_GET(self):
        library = parse_qs(urlparse(self.path).query)["parentId"][0]
        status = 200
        if mode["name"] == "together":
            try:
                gathering.wait()
            except threading.BrokenBarrierError:
                status = 503
            if library == "library-a":
                # Last to answer, though first asked for.
                time.sleep(0.2)
        elif mode["name"] == "count":
            with in_flight_guard:
                in_flight["now"] += 1
                in_flight["most"] = max(in_flight["most"], in_flight["now"])
            time.sleep(0.3)
            with in_flight_guard:
                in_flight["now"] -= 1
        elif mode["name"] == "outage" and library == "library-b":
            status = 503
        body = (b'{"Items": [{"Id": "%s-book", "Type": "AudioBook"}], "TotalRecordCount": 1}'
                % library.encode())
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        # The test prints only what went wrong.
        pass


server = ThreadingHTTPServer(("127.0.0.1", 0), PretendJellyfin)
threading.Thread(target=server.serve_forever, daemon=True).start()
os.environ["JELLYFIN_URL"] = f"http://127.0.0.1:{server.server_address[1]}"

libraries = ["library-a", "library-b", "library-c"]
jellyfin.library_ids = lambda medium: libraries if medium == "book" else []

# --- three libraries, listed together ---
try:
    listed = jellyfin.books("user-1")
except jellyfin.JellyfinUnavailable as exc:
    failures.append(f"the libraries were not listed at the same time: {exc}")
else:
    check("the books come back in library order",
          [book["Id"] for book in listed],
          ["library-a-book", "library-b-book", "library-c-book"])
    check("each book says which library it is in",
          [book["_library"] for book in listed], libraries)

# --- more libraries than are listed at once ---
mode["name"] = "count"
libraries[:] = ["library-a", "library-b", "library-c", "library-d", "library-e"]
listed = jellyfin.books("user-1")
check("five libraries are all listed", len(listed), 5)
check("no more than three listings at once", in_flight["most"], 3)

# --- one library cannot be listed ---
mode["name"] = "outage"
libraries[:] = ["library-a", "library-b", "library-c"]
try:
    listed = jellyfin.books("user-1")
    failures.append(f"a library that could not be listed was taken for an empty one: {listed!r}")
except jellyfin.JellyfinUnavailable:
    pass

server.shutdown()
harness.discard(DB_PATH)
if failures:
    print("\n".join(failures))
    sys.exit(1)
print("ok")
