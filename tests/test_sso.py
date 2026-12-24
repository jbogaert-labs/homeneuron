"""Single sign-on with a provider on this machine: which account it opens, and what ends it."""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from fastapi.testclient import TestClient

from lokaleai import auth
from lokaleai.security import totp_now
from tests.conftest import setup_admin
from tests.test_sessions import PW, browser, login, set_up_mfa


class Provider(BaseHTTPRequestHandler):
    """Answers for whoever is logged in there (server.sub). Every path is a provider of its own."""

    def do_GET(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.cookies.append(self.headers.get("Cookie"))
        base = f"http://127.0.0.1:{self.server.server_port}/{self.path.split('/')[1]}"
        answer = {"issuer": base, "access_token": "x", "sub": self.server.sub}
        answer |= {f"{k}_endpoint": f"{base}/{k}" for k in ("authorization", "token", "userinfo")}
        self.send_response(200)
        self.send_header("Set-Cookie", f"visitor={self.server.sub}; Path=/")
        self.end_headers()
        self.wfile.write(json.dumps(answer).encode())

    do_POST = do_GET

    def log_message(self, *args):
        pass


@pytest.fixture
def provider(settings):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    server.sub, server.cookies = "1", []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    settings.oidc_issuer = f"http://127.0.0.1:{server.server_port}/first"
    settings.oidc_client_id, settings.public_url = "homeneuron", "http://testserver"
    yield server
    server.shutdown()
    server.server_close()


def start(c, url="/api/auth/oidc/start"):
    """The state that the provider sends back."""
    return re.search(r"state=([^&]+)", c.get(url, follow_redirects=False).headers["location"])[1]


def finish(c, state):
    """Where the browser ends up after the provider. After a login the key for the page is in that address."""
    r = c.get("/api/auth/oidc/callback", params={"code": "x", "state": state}, follow_redirects=False)
    place, _, key = r.headers["location"].partition("?page=")
    assert key == r.headers.get("X-LAI-Page", "")
    return place


def sso(c):
    return finish(c, start(c))


def start_link(c, **body):
    return start(c, c.post("/api/auth/oidc/link", json={"password": PW, **body}).json()["url"])


class Meanwhile:
    """In place of the lock of the database: `do` runs each time that someone else could get in between."""

    def __init__(self, lock, do):
        self.lock, self.do, self.busy = lock, do, False

    def __enter__(self):
        self.lock.acquire()

    def __exit__(self, *exc):
        self.lock.release()
        if not self.busy:
            self.busy = True
            self.do()
            self.busy = False


@pytest.mark.parametrize("path", ("logout-all", "password"))
def test_sso_login_while_all_sessions_are_ended(provider, client, monkeypatch, path):
    setup_admin(client)
    assert finish(client, start_link(client)) == "/#/account?linked=1"
    other, db = browser(client), client.ctx.db
    assert sso(other) == "/#/" and other.get("/api/plugins").status_code == 200
    with monkeypatch.context() as m:
        m.setattr(db, "_lock", Meanwhile(db._lock, lambda: sso(other)))
        assert client.post(f"/api/auth/{path}", json={"current": PW, "new": PW + "2"}).status_code == 200
    assert other.get("/api/plugins").status_code == 401
    assert "oidc_not_linked" in sso(other)


def test_sso_login_always_needs_the_key(provider, client):
    """Any page can open the address where it starts, so here the cookie alone is never enough."""
    setup_admin(client)
    finish(client, start_link(client))
    c = TestClient(client.app, headers={"X-LAI": "1"})
    assert sso(c) == "/#/" and c.get("/api/plugins").status_code == 401


def test_link_is_finished_by_the_session_that_started_it(provider, client):
    setup_admin(client)
    other = browser(client)
    login(other)
    state = start_link(other)
    secret = set_up_mfa(client)
    assert login(other).json() == {"mfa_required": True}
    assert "oidc_state" in finish(other, state)
    assert other.post("/api/auth/mfa", json={"code": totp_now(secret)}).status_code == 200
    assert "oidc_state" in finish(other, state)
    assert client.get("/api/auth/status").json()["user"]["oidc_linked"] is False


def test_link_while_all_sessions_are_ended(provider, client, monkeypatch):
    setup_admin(client)
    other = browser(client)
    login(other)
    state, real = start_link(other), auth.optional_user

    def look(request):
        user = real(request)
        if request.url.path.endswith("/callback"):
            client.post("/api/auth/logout-all")
        return user

    monkeypatch.setattr(auth, "optional_user", look)
    finish(other, state)
    assert client.ctx.db.one("SELECT oidc_sub FROM users")[0] is None


def test_links_belong_to_one_provider(provider, client):
    """A user number only means something at the provider that gave it."""
    c, setting = client.ctx, client.ctx.settings
    setup_admin(client)
    assert finish(client, start_link(client)) == "/#/account?linked=1"
    first = setting.oidc_issuer

    def use(issuer):
        setting.oidc_issuer = issuer
        c.state.pop("oidc_meta", None)  # what a restart does

    use(first + "/")
    assert sso(browser(client)) == "/#/"  # the same one, written differently
    use("http://127.0.0.1:9/away")
    assert "oidc_unavailable" in client.get("/api/auth/oidc/start", follow_redirects=False).headers["location"]
    use(first)
    assert sso(browser(client)) == "/#/"  # one that never answered changes nothing
    use(first.replace("first", "second"))
    assert "oidc_not_linked" in sso(browser(client))
    assert client.get("/api/auth/status").json()["user"]["oidc_linked"] is False
    assert finish(client, start_link(client)) == "/#/account?linked=1"  # link again there
    assert sso(browser(client)) == "/#/"


def test_visitors_do_not_share_cookies_of_the_provider(provider, client):
    setup_admin(client)
    sso(browser(client))
    provider.sub = "2"
    provider.cookies.clear()
    sso(browser(client))
    assert provider.cookies and not any(provider.cookies)
