"""The first run where Jellyfin is as new as this is.

`compose.jellyfin.yaml` starts both at once and says where Jellyfin is, which
makes two things ordinary that used to be rare: an address the deployment
decides, and somebody signing in here before Jellyfin has any accounts. And
somebody with neither probably has no Radarr either, so the connections page
says where to get one.
"""
import harness

DB = harness.setup(JELLYFIN_TOKEN="", JELLYFIN_URL="http://jellyfin.invalid:8096")

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import (backends, config, jellyfin, main, media, settings,  # noqa: E402
                 setup, store)

check = harness.Check("setup in a new household")
store.init()
settings.forget()
client = TestClient(main.app, raise_server_exceptions=False)

PASSWORD = "right"


class FakeJellyfin:
    """Answers the way a stock Jellyfin 12.4 was seen to, set up or not."""

    def __init__(self) -> None:
        self.set_up = False
        #: What `/System/Info/Public` answers with.
        self.info_status = 200
        self.hosts_asked: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.hosts_asked.append(request.url.host)
        if request.url.path == "/System/Info/Public":
            return httpx.Response(self.info_status,
                                  json={"StartupWizardCompleted": self.set_up})
        if request.url.path == "/Users/AuthenticateByName":
            if not self.set_up or PASSWORD not in request.content.decode():
                return httpx.Response(401)
            return httpx.Response(200, json={
                "AccessToken": "their-token",
                "User": {"Id": "u1", "Name": "tester",
                         "Policy": {"IsAdministrator": True}}})
        return httpx.Response(404)


server = FakeJellyfin()
real_client = httpx.Client
httpx.Client = lambda **kwargs: real_client(
    **kwargs, transport=httpx.MockTransport(server))


def sign_in(password: str = PASSWORD, address: str = "") -> str:
    """Submit the setup form and return where it sent the browser."""
    answer = client.post("/setup", data={"jellyfin_url": address,
                                         "username": "tester",
                                         "password": password},
                         follow_redirects=False)
    return httpx.URL(answer.headers["location"]).params.get("msg", "")


# --- the address the deployment decided --------------------------------------
page = client.get("/setup").text
check.that('value="http://jellyfin.invalid:8096" readonly' in page,
           "an address held in the environment is shown and not editable")
check.that('name="jellyfin_url"' not in page, "and is not submitted either")

# --- signing in before Jellyfin has any accounts -------------------------------
too_early = sign_in()
check.that("has not been set up yet" in too_early,
           f"signing in too early says what to do first: {too_early!r}")
check.equal(config.JELLYFIN_TOKEN, "", "and keeps no credential")

server.info_status = 503
check.that("did not accept" in sign_in(),
           "a Jellyfin that will not say leaves the ordinary refusal")
server.info_status = 200

# --- and after -----------------------------------------------------------------
server.set_up = True
check.that("did not accept" in sign_in(password="wrong"),
           "a wrong password on a finished Jellyfin is still a wrong password")

server.hosts_asked.clear()
connected = sign_in(address="http://elsewhere.invalid:8096")
check.that("Connected to Jellyfin as tester" in connected,
           f"the account just made is accepted: {connected!r}")
check.equal(set(server.hosts_asked), {"jellyfin.invalid"},
            "at the address that will be used, not a different one posted here")

# --- where to get the tools ------------------------------------------------------
ADMIN = jellyfin.User(id="u1", name="tester", is_admin=True)
jellyfin.user = lambda name=None: ADMIN
jellyfin.user_from_token = lambda token: ADMIN
media.available = lambda: {}
INSTALL_LINKS = {
    "Radarr": setup.RADARR_INSTALL_URL,
    "Sonarr": setup.SONARR_INSTALL_URL,
    "Listenarr": setup.LISTENARR_INSTALL_URL,
    "buskarr": setup.BUSKARR_INSTALL_URL,
}


def link_to(label: str) -> str:
    return f'<a href="{INSTALL_LINKS[label]}">How to install {label}</a>'


page = client.get("/backends").text
for label in INSTALL_LINKS:
    check.that(link_to(label) in page,
               f"{label} is not connected, so the page says where to get it")
check.that("audiobook fork of Jellyfin" in page,
           "and that Listenarr is no use beside a stock Jellyfin")
check.equal(page.count("How to install"), len(INSTALL_LINKS),
            "and the recommendation sources, which are not a tool, get no link")

settings.put("RADARR_URL", "http://radarr.invalid:7878")
settings.put("RADARR_API_KEY", "a-key")
backends.status = lambda medium, force=False: backends.Status(
    medium, medium, configured=medium == "movie", reachable=False)
page = client.get("/backends").text
check.that(link_to("Radarr") not in page,
           "a tool that is connected is not offered for installing, even while "
           "it is not answering")
check.that(link_to("Sonarr") in page, "and the others still are")

httpx.Client = real_client
harness.cleanup()
raise SystemExit(check.report())
