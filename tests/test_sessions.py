"""When a session starts, what it may do and when it ends."""

from fastapi.testclient import TestClient

from lokaleai import auth
from lokaleai.security import totp_now
from tests.conftest import last_code, setup_admin

PW = "correct horse battery"


def browser(client):
    """Another browser on the same app, with cookies of its own."""
    return TestClient(client.app, headers={"X-LAI": "1"})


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
