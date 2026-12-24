"""When a session starts, what it may do and when it ends."""

import os
import time

import pytest
from fastapi.testclient import TestClient

from lokaleai import auth
from lokaleai.security import totp_now
from tests.conftest import Browser, last_code, setup_admin

PW = "correct horse battery"


def browser(client):
    """Another browser on the same app, with cookies of its own."""
    return Browser(client.app)


def login(c, name="admin", password=PW):
    return c.post("/api/auth/login", json={"username": name, "password": password})


def set_up_mfa(c, password=PW):
    """Returns the secret, so that the test can make codes."""
    secret = c.post("/api/auth/totp/begin", json={"password": password}).json()["secret"]
    assert c.post("/api/auth/totp/confirm", json={"code": last_code(secret)}).status_code == 200
    return secret


def test_setting_up_mfa_ends_the_other_sessions(client):
    setup_admin(client)
    other = browser(client)
    assert login(other).json() == {"mfa_required": False}
    assert other.get("/api/plugins").status_code == 200
    first = set_up_mfa(client)
    assert client.get("/api/users").status_code == 200  # this browser gave a code
    assert other.get("/api/plugins").json()["detail"] == "login_required"

    # The same for a new authenticator: a code from the old one no longer counts.
    assert login(other).json() == {"mfa_required": True}
    assert other.post("/api/auth/mfa", json={"code": totp_now(first)}).status_code == 200
    assert other.get("/api/users").status_code == 200
    set_up_mfa(client)
    assert client.get("/api/users").status_code == 200
    assert other.get("/api/plugins").json()["detail"] == "login_required"


def test_login_while_mfa_is_being_set_up(client, monkeypatch):
    """The password was checked before, the session starts after: it still needs a code."""
    setup_admin(client)
    other, real = browser(client), auth.verify_password

    def check(password, stored):
        ok = real(password, stored)
        monkeypatch.setattr(auth, "verify_password", real)
        set_up_mfa(client)
        return ok

    monkeypatch.setattr(auth, "verify_password", check)
    assert login(other).status_code == 200
    assert other.get("/api/plugins").json()["detail"] == "mfa_required"


def copy_of(c):
    """A browser that holds a copy of this browser's session cookie and of the key of its page."""
    other = browser(c)
    other.cookies.set("lai_session", c.cookies.get("lai_session"))
    other.headers["X-LAI-Page"] = c.headers["X-LAI-Page"]
    return other


def test_the_session_gets_a_new_token(admin):
    """After the code, a new password and a new authenticator, the cookie from before is worth nothing."""
    c = browser(admin)
    assert login(c).json() == {"mfa_required": True}
    before = copy_of(c)
    assert c.post("/api/auth/mfa", json={"code": totp_now(admin.totp_secret)}).status_code == 200
    assert c.get("/api/users").status_code == 200
    assert before.get("/api/users").status_code == 401

    before = copy_of(c)
    assert before.get("/api/users").status_code == 200
    assert c.post("/api/auth/password", json={"current": PW, "new": "another long password"}).status_code == 200
    assert c.get("/api/users").status_code == 200
    assert before.get("/api/users").status_code == 401

    before = copy_of(c)
    set_up_mfa(c, "another long password")
    assert c.get("/api/users").status_code == 200
    assert before.get("/api/users").status_code == 401


def test_a_login_in_the_page_is_the_cookie_and_its_key(admin):
    """A browser sends the cookies of an address to every port on it, so also to other apps on the same machine."""
    c, second, new = browser(admin), browser(admin), "another long password"
    login(second)  # has a key too, of another session

    def cookie_is_not_enough():
        elsewhere, key = TestClient(c.app, headers={"X-LAI": "1"}, cookies=c.cookies), c.headers["X-LAI-Page"]
        code = {"code": totp_now(admin.totp_secret, time.time() + 30)}
        for other in (None, "", "none", "é", second.headers["X-LAI-Page"], key[:-1], key + "0"):
            h = {} if other is None else {"X-LAI-Page": other.encode()}
            assert elsewhere.get("/api/users", headers=h).json()["detail"] == "login_required"
            assert elsewhere.post("/api/auth/mfa", json=code, headers=h).json()["detail"] == "login_required"
            status = elsewhere.get("/api/auth/status", headers=h).json()
            assert status["user"] is None and status["mfa_pending"] is False
        return True

    login(c)
    assert cookie_is_not_enough()
    assert c.post("/api/auth/mfa", json={"code": totp_now(admin.totp_secret)}).status_code == 200
    assert c.get("/api/users").status_code == 200 and cookie_is_not_enough()
    assert c.post("/api/auth/password", json={"current": PW, "new": new}).status_code == 200
    assert c.get("/api/users").status_code == 200 and cookie_is_not_enough()
    set_up_mfa(c, new)
    assert c.get("/api/users").status_code == 200 and cookie_is_not_enough()
    assert not any("X-LAI-Page" in c.get(path).headers for path in ("/", "/api/auth/status", "/api/users"))


def test_a_script_needs_only_the_cookie(admin):
    """So does a page that was opened before an update: it does not say that it keeps a key."""
    c = TestClient(admin.app, headers={"X-LAI": "1"})
    assert "X-LAI-Page" not in login(c).headers
    r = c.post("/api/auth/mfa", json={"code": totp_now(admin.totp_secret)})
    assert r.status_code == 200 and "X-LAI-Page" not in r.headers
    assert c.get("/api/users").status_code == 200


def test_a_new_token_does_not_extend_the_session(admin):
    db, end = admin.ctx.db, "SELECT expires FROM sessions WHERE user_id=1"
    db.execute("UPDATE sessions SET expires=expires-3600")
    before = db.one(end)[0]
    assert admin.post("/api/auth/password", json={"current": PW, "new": "another long password"}).status_code == 200
    assert db.one(end)[0] == before


def test_a_code_for_a_session_that_has_ended(admin, monkeypatch):
    """Logged out everywhere while the code was checked: it does not come back."""
    c, real = browser(admin), auth._use_code
    login(c)

    def use(*args):
        admin.ctx.db.execute("DELETE FROM sessions")
        return real(*args)

    monkeypatch.setattr(auth, "_use_code", use)
    assert c.post("/api/auth/mfa", json={"code": totp_now(admin.totp_secret)}).status_code == 401
    assert admin.ctx.db.one("SELECT COUNT(*) FROM sessions")[0] == 0


def test_wrong_codes_do_not_lock_out_a_known_browser(admin):
    """Like wrong passwords: the browser that the owner used before has a limit of its own."""

    def code(c, value):
        return c.post("/api/auth/mfa", json={"code": value}).status_code

    owner, other, secret = browser(admin), browser(admin), admin.totp_secret
    login(owner)
    assert code(owner, totp_now(secret)) == 200
    owner.post("/api/auth/logout")
    login(other)
    assert [code(other, "wrong") for _ in range(9)][-1] == 429
    login(owner)
    assert code(owner, totp_now(secret, time.time() + 30)) == 200
    assert [code(owner, "wrong") for _ in range(9)][-1] == 429


def lock_out(c, name):
    """Wrong passwords until a browser that is not known has to wait."""
    assert [login(c, name, "wrong").status_code for _ in range(9)][-1] == 429


@pytest.mark.parametrize("what, body", (("password", {"password": "given by an admin"}), ("reset-mfa", None)))
def test_a_reset_ends_what_was_there_before(admin, what, body):
    """The sessions of the account, and the limit of its own that a known browser has."""
    kim, first = browser(admin), "for the first time"
    assert admin.post("/api/users", json={"username": "kim", "password": first, "role": "viewer"}).status_code == 200
    login(kim, "kim", first)
    assert kim.post("/api/auth/password", json={"current": first, "new": PW}).status_code == 200
    set_up_mfa(kim)
    lock_out(browser(admin), "kim")
    assert login(kim, "kim").status_code == 200
    user = next(u["id"] for u in admin.get("/api/users").json() if u["username"] == "kim")
    assert admin.post(f"/api/users/{user}/{what}", json=body).status_code == 200
    assert kim.get("/api/auth/status").json()["user"] is None
    assert login(kim, "kim", body["password"] if body else PW).status_code == 429


@pytest.mark.parametrize("what", ("password", "authenticator"))
def test_only_this_browser_stays_known(admin, what):
    """After a new password or authenticator of your own."""
    mine, other, new = browser(admin), browser(admin), PW
    for c, when in ((mine, 0), (other, 30)):
        login(c)
        code = {"code": totp_now(admin.totp_secret, time.time() + when)}
        assert c.post("/api/auth/mfa", json=code).status_code == 200
    if what == "password":
        new = "another long password"
        assert mine.post("/api/auth/password", json={"current": PW, "new": new}).status_code == 200
    else:
        set_up_mfa(mine)
    lock_out(browser(admin), "admin")
    assert login(mine, password=new).status_code == 200
    assert login(other, password=new).status_code == 429


def test_setup_token_when_the_users_are_gone(client):
    """Someone removed the accounts from the database by hand, to start over without a restart."""
    setup_admin(client)
    state, f = client.ctx.state, client.ctx.settings.setup_token_file
    assert "setup_token" not in state and not f.exists()
    client.ctx.db.execute("DELETE FROM users")
    c, body = browser(client), {"username": "new", "password": PW}
    assert c.post("/api/auth/setup", json=body).status_code == 403
    assert c.get("/api/auth/status").json()["setup_token"] is True
    assert c.post("/api/auth/setup", json=body | {"token": f.read_text().strip()}).status_code == 200
    assert "setup_token" not in state and not f.exists()


def test_setup_token_is_private_from_the_start(client, monkeypatch):
    """The file never has wider rights, not even for a moment."""
    f = client.ctx.settings.setup_token_file
    client.ctx.state.pop("setup_token")
    f.unlink()
    monkeypatch.setattr(type(f), "chmod", lambda *args: None)
    old = os.umask(0o022)
    try:
        token = auth.ensure_setup_token(client.ctx)
    finally:
        os.umask(old)
    assert f.read_text().strip() == token and f.stat().st_mode & 0o777 == 0o600
