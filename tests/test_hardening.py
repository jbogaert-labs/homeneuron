"""Regression tests for the second security review."""

import re
import socket
import ssl
import subprocess
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from lokaleai import __version__, auth, crash, security
from lokaleai.helper import value_ok
from lokaleai.main import NoQuery, create_app, trusted_proxies
from tests.conftest import free_port, setup_admin

ODD = ["wachtwoord-met-€-teken", "Zomer-in-België-2026", "пароль-подлиннее", "密码密码密码密码密码密码"]


def login(c, name, pw):
    return c.post("/api/auth/login", json={"username": name, "password": pw})


@pytest.mark.parametrize("pw", ODD)
def test_non_ascii_passwords(client, pw):
    assert setup_admin(client, "admin", pw).status_code == 200
    client.post("/api/auth/logout")
    assert login(client, "admin", pw).status_code == 200
    r = client.post("/api/auth/password", json={"current": pw, "new": pw})
    assert r.status_code == 400 and r.json()["detail"] == "password_unchanged"
    assert client.post("/api/auth/password", json={"current": pw, "new": pw + "é"}).status_code == 200
    assert client.post("/api/auth/password", json={"current": pw + "é", "new": "plain ascii pw"}).status_code == 200


def test_non_ascii_temporary_password_can_be_replaced(admin):
    c = admin
    c.post("/api/users", json={"username": "bob", "password": "eerste-wachtwoord", "role": "viewer"})
    bob = next(u["id"] for u in c.get("/api/users").json() if u["username"] == "bob")
    c.ctx.db.execute("UPDATE users SET oidc_sub='sub-1' WHERE id=?", (bob,))
    assert c.post(f"/api/users/{bob}/password", json={"password": "Tijdelijk-wachtwoord-é1"}).status_code == 200
    assert c.ctx.db.one("SELECT oidc_sub FROM users WHERE id=?", (bob,))["oidc_sub"] is None  # reset drops the SSO link
    c.post("/api/auth/logout")
    assert login(c, "bob", "Tijdelijk-wachtwoord-é1").status_code == 200
    r = c.post("/api/auth/password", json={"current": "Tijdelijk-wachtwoord-é1", "new": "nieuw-wachtwoord"})
    assert r.status_code == 200


def test_login_burst_does_not_block_the_app(client, monkeypatch):
    """Many logins at once: most are refused at once, the limit holds, and other routes keep answering."""
    setup_admin(client, "admin", "long enough pw")
    client.post("/api/auth/logout")
    running = []
    real = security.hashlib.scrypt

    def slow(*a, **k):
        running.append(1)
        time.sleep(0.15)
        return real(*a, **k)

    monkeypatch.setattr(security.hashlib, "scrypt", slow)
    codes = []
    ths = [threading.Thread(target=lambda i=i: codes.append(login(client, f"u{i}", "x").status_code)) for i in range(60)]
    for t in ths:
        t.start()
    time.sleep(0.05)
    t0 = time.time()
    assert client.get("/healthz").json()["ok"] and client.get("/app.js").status_code == 200
    assert time.time() - t0 < 1.5
    for t in ths:
        t.join()
    assert set(codes) <= {401, 429, 503} and 503 in codes
    assert len(running) <= auth._MAX_FAILS_IP
    # Refused because busy is not a failed login.
    assert sum(len(v) for k, v in auth._FAILS.items() if k.startswith("ip:")) == codes.count(401)


def test_known_device_is_not_locked_out_by_others(client):
    setup_admin(client, "admin", "long enough pw")
    client.post("/api/auth/logout")
    assert login(client, "admin", "long enough pw").status_code == 200
    device = client.cookies.get(auth.DEVICE_COOKIE)
    assert device
    client.cookies.clear()
    codes = [login(client, "admin", "wrong").status_code for _ in range(10)]
    codes += [login(client, f"x{i}", "wrong").status_code for i in range(40)]
    assert codes[-1] == 429 and login(client, "admin", "long enough pw").status_code == 429
    # A forged cookie changes nothing; the owner's browser still gets in, but has a limit of its own.
    client.cookies.set(auth.DEVICE_COOKIE, device[:-4] + "0000", path="/api/auth")
    assert login(client, "admin", "long enough pw").status_code == 429
    client.cookies.clear()
    client.cookies.set(auth.DEVICE_COOKIE, device, path="/api/auth")
    assert login(client, "admin", "long enough pw").status_code == 200
    assert [login(client, "admin", "wrong").status_code for _ in range(9)][-1] == 429


def test_sso_start_flood_and_odd_cookies(client):
    c = client.ctx
    c.settings.oidc_issuer, c.settings.oidc_client_id = "https://idp.example/", "x"
    c.settings.public_url = "https://ai.example"

    def handler(req):
        if req.url.path.endswith("openid-configuration"):
            base = "https://idp.example"
            meta = {k + "_endpoint": f"{base}/{k}" for k in ("authorization", "token", "userinfo")}
            return httpx.Response(200, json={"issuer": base, **meta})
        if req.url.path == "/token":
            return httpx.Response(200, json={"access_token": "a"})
        return httpx.Response(200, json={"sub": "nobody"})

    c.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    def start():
        r = client.get("/api/auth/oidc/start", follow_redirects=False)
        assert "redirect_uri=https%3A%2F%2Fai.example%2F" in r.headers["location"]
        return re.search(r"state=([^&]+)", r.headers["location"])[1], r.cookies.get(auth.OIDC_COOKIE)

    state, cookie = start()
    for _ in range(250):
        start()

    def callback(value, st=state):
        client.cookies.clear()
        head = {"Cookie": f"{auth.OIDC_COOKIE}=".encode() + value}
        r = client.get("/api/auth/oidc/callback", params={"code": "c", "state": st}, headers=head, follow_redirects=False)
        return r.headers["location"]

    assert "oidc_not_linked" in callback(cookie.encode())  # reached the provider: the login was still valid
    for bad in (b"", "é".encode(), b"enc1:AAAA", b"enc1:!", cookie.encode()[:-6] + b"AAAAA="):
        assert "oidc_state" in callback(bad)
    assert "oidc_state" in callback(cookie.encode(), "é")
    assert "oidc_state" in callback(cookie.encode(), start()[0])


def test_number_checks_are_ascii():
    for val in ("١٢٣٤", "²", "12345678901", "", "-1", "1\n"):
        assert not value_ok({"key": "PORT", "type": "port"}, val)
        assert not value_ok({"key": "N", "type": "int"}, val)
    assert not value_ok({"key": "H", "type": "ip"}, "1.2.3.²")
    assert value_ok({"key": "PORT", "type": "port"}, "8095")


def test_scrypt_cost_is_clamped(monkeypatch):
    monkeypatch.setenv("LAI_SCRYPT_LOG2N", "20")
    assert security._n() == 2**17


def test_trusted_proxies():
    assert trusted_proxies("10.0.0.5, 192.168.1.0/24") == ["10.0.0.5", "192.168.1.0/24"]
    for bad in ("*", "0.0.0.0/0", "::/0", "0.0.0.0/1,128.0.0.0/1", "", "nonsense"):
        assert trusted_proxies(bad) == ["127.0.0.1"]


def test_redact_whole_authorization():
    for line in ("Authorization: Bearer abc.def.ghi", '"authorization": "Basic YWJjZGVm"', "authorization=abc.def.ghi"):
        out = crash.redact(line)
        assert "def" not in out and "YWJj" not in out, out
    assert "media-01" not in crash.redact("host=media-01.lan failed")
    assert "nas" not in crash.redact("nas.home.arpa refused")


def test_access_log_has_no_query():
    import logging

    rec = logging.LogRecord("uvicorn.access", 20, "", 0, "%s %s %s %s %s", ("ip", "GET", "/cb?code=secret", "1.1", 200), None)
    assert NoQuery().filter(rec) and "secret" not in rec.getMessage()


def test_compose_example_uses_this_version():
    assert f"lokale-ai:v{__version__} " in Path("docker-compose.yml").read_text()


def test_direct_https(settings, tmp_path):
    """The direct HTTPS listener: login works there with Secure cookies, and a bad certificate only switches it off."""
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2",
         "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True,
    )  # fmt: skip
    settings.host, settings.port, settings.tls_port = "127.0.0.1", free_port(), free_port()
    settings.tls_cert, settings.tls_key = str(cert), str(key)
    settings.secure_cookies, settings.public_url = True, "https://ai.example"
    settings.admin_user, settings.admin_password = "admin", "long enough pw"

    def run():
        cfg = uvicorn.Config(create_app(settings), host="127.0.0.1", port=settings.port, log_level="error")
        server = uvicorn.Server(cfg)
        th = threading.Thread(target=server.run, daemon=True)
        th.start()
        for _ in range(200):
            if server.started:
                return server, th
            time.sleep(0.05)
        raise AssertionError("not started")

    server, th = run()
    base = f"https://127.0.0.1:{settings.tls_port}"
    with httpx.Client(base_url=base, verify=ssl.create_default_context(cafile=str(cert)), headers={"X-LAI": "1"}) as c:
        for _ in range(50):
            try:
                st = c.get("/api/auth/status").json()
                break
            except httpx.ConnectError:
                time.sleep(0.1)
        assert st["https_only"] and st["tls_port"] == settings.tls_port and st["public_url"] == "https://ai.example"
        r = c.post("/api/auth/login", json={"username": "admin", "password": "long enough pw"})
        assert "Secure" in r.headers["set-cookie"]
        assert c.get("/api/auth/status").json()["user"]["username"] == "admin"
    server.should_exit = True
    th.join(15)
    assert not th.is_alive()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", settings.tls_port), 1)

    cert.write_text("broken")
    server, th = run()
    st = httpx.get(f"http://127.0.0.1:{settings.port}/api/auth/status").json()
    assert st["tls_port"] is None
    server.should_exit = True
    th.join(15)
