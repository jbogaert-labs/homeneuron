from lokaleai.security import hash_password, totp_now, verify_password, verify_totp
from tests.conftest import last_code, setup_admin


def test_password_hash_roundtrip():
    h = hash_password("geheim-wachtwoord")
    assert verify_password("geheim-wachtwoord", h)
    assert not verify_password("fout", h)
    assert not verify_password("x", "garbage")


def test_totp():
    from lokaleai.security import new_totp_secret

    s = new_totp_secret()
    assert verify_totp(s, totp_now(s))
    assert not verify_totp(s, "abc")


def test_setup_only_once(client):
    st = client.get("/api/auth/status").json()
    assert st["needs_setup"] is True
    assert client.post("/api/auth/setup", json={"username": "a", "password": "long enough pw"}).status_code == 403  # no token
    assert setup_admin(client, "a", "short").status_code == 400
    assert setup_admin(client, "  ", "long enough pw").status_code == 400
    assert setup_admin(client, "a", "long enough pw").status_code == 200
    assert not client.ctx.settings.setup_token_file.exists()
    assert setup_admin(client, "b", "long enough pw").status_code == 409


def test_csrf_header_required(client):
    r = client.post("/api/auth/login", json={"username": "x", "password": "y"}, headers={"X-LAI": ""})
    assert r.status_code == 403


def test_login_mfa_flow(admin):
    c = admin
    c.post("/api/auth/logout")
    assert c.get("/api/plugins").status_code == 401
    assert c.post("/api/auth/login", json={"username": "admin", "password": "wrong"}).status_code == 401
    r = c.post("/api/auth/login", json={"username": "admin", "password": "correct horse battery"})
    assert r.json() == {"mfa_required": True}
    assert c.get("/api/plugins").status_code == 401  # MFA pending
    wrong = "000000" if totp_now(c.totp_secret) != "000000" else "111111"
    assert c.post("/api/auth/mfa", json={"code": wrong}).status_code == 401
    code = totp_now(c.totp_secret)
    assert c.post("/api/auth/mfa", json={"code": code}).status_code == 200
    assert c.get("/api/plugins").status_code == 200
    # The same code cannot be used twice (replay), and odd digits are refused cleanly.
    c.post("/api/auth/logout")
    c.post("/api/auth/login", json={"username": "admin", "password": "correct horse battery"})
    assert c.post("/api/auth/mfa", json={"code": code}).status_code == 401
    assert c.post("/api/auth/mfa", json={"code": "١٢٣٤٥٦"}).status_code == 401
    assert "mfa_failed" in [a["action"] for a in c.ctx.db.all("SELECT action FROM audit")]


def test_admin_needs_mfa(client):
    setup_admin(client, "admin", "long enough pw")
    r = client.post("/api/p/ollama/load", json={"model": "llama3.1:8b"})
    assert r.status_code == 403 and r.json()["detail"] == "mfa_setup_required"


def test_viewer_cannot_admin(admin):
    c = admin
    assert c.post("/api/users", json={"username": "kijk", "password": "kijker-wachtwoord", "role": "viewer"}).status_code == 200
    c.post("/api/auth/logout")
    c.post("/api/auth/login", json={"username": "kijk", "password": "kijker-wachtwoord"})
    # A password chosen by an admin is replaced first.
    assert c.get("/api/p/ollama/status").json()["detail"] == "password_change_required"
    c.post("/api/auth/password", json={"current": "kijker-wachtwoord", "new": "eigen-wachtwoord-é"})
    assert c.get("/api/p/ollama/status").status_code == 200
    assert c.post("/api/p/ollama/unload", json={"model": "x", "confirm": "x"}).status_code == 403
    assert c.get("/api/users").status_code == 403


def test_checks_look_at_the_path_only(admin):
    """The Host header does not count, also with the oldest version of Starlette that is allowed."""
    c = admin
    c.post("/api/users", json={"username": "kijk", "password": "kijker-wachtwoord", "role": "viewer"})
    c.post("/api/auth/logout")
    c.post("/api/auth/login", json={"username": "kijk", "password": "kijker-wachtwoord"})
    r = c.get("/api/plugins", headers={"Host": "testserver/api/auth/password?"})
    assert r.status_code == 403 and r.json()["detail"] == "password_change_required"
    r = c.post("/api/auth/logout", headers={"Host": "testserver/?", "X-LAI": ""})
    assert r.status_code == 403 and r.json()["detail"] == "csrf"


def test_oidc_disabled_by_default(client):
    assert client.get("/api/auth/oidc/start", follow_redirects=False).status_code == 404


def test_rate_limit(client):
    setup_admin(client, "admin", "long enough pw")
    client.post("/api/auth/logout")
    codes = [client.post("/api/auth/login", json={"username": "rl", "password": "x"}).status_code for _ in range(10)]
    assert codes[-1] == 429


def test_oidc_link_and_login(client, settings, monkeypatch):
    """Full OIDC flow against a mocked IdP: link from a local account, then SSO login; unknown sub is refused."""
    import httpx

    c = client.ctx
    c.settings.oidc_issuer = "https://idp.example/app/"
    c.settings.oidc_client_id = "lokale-ai"
    assert client.get("/api/auth/oidc/start").status_code == 404  # no SSO without a public URL
    c.settings.public_url = "http://testserver"
    c.settings.oidc_client_secret = ""
    seen = {}
    sub = {"v": "user-123"}
    meta_issuer = {"v": "https://idp.example/app/"}

    def handler(req: httpx.Request):
        if req.url.path.endswith("openid-configuration"):
            return httpx.Response(
                200,
                json={
                    "issuer": meta_issuer["v"],
                    "authorization_endpoint": "https://idp.example/authorize",
                    "token_endpoint": "https://idp.example/token",
                    "userinfo_endpoint": "https://idp.example/userinfo",
                },
            )
        if req.url.path == "/token":
            seen["form"] = req.content.decode()
            return httpx.Response(200, json={"access_token": "at"})
        if req.url.path == "/userinfo":
            return httpx.Response(200, json={"sub": sub["v"]})
        return httpx.Response(404)

    c.http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    setup_admin(client, "admin", "long enough pw")
    # The old GET link start no longer links anything: it is a plain SSO login start.
    r = client.get("/api/auth/oidc/start?link=1", follow_redirects=False)
    assert "state=" in r.headers["location"]
    # Linking needs the password, through a POST (CSRF header) that hands out a one-time start URL.
    assert client.post("/api/auth/oidc/link", json={"password": "wrong"}).status_code == 400
    url = client.post("/api/auth/oidc/link", json={"password": "long enough pw"}).json()["url"]
    r = client.get(url, follow_redirects=False)
    state = r.headers["location"].split("state=")[1].split("&")[0]
    assert "error" in client.get(url, follow_redirects=False).headers["location"]  # ticket is single use
    r = client.get(f"/api/auth/oidc/callback?code=x&state={state}", follow_redirects=False)
    assert r.headers["location"].startswith("/#/account")
    assert "client_secret" not in seen["form"] and "code_verifier" in seen["form"]
    client.post("/api/auth/logout")
    r = client.get("/api/auth/oidc/start", follow_redirects=False)
    state = r.headers["location"].split("state=")[1].split("&")[0]
    r = client.get(f"/api/auth/oidc/callback?code=x&state={state}", follow_redirects=False)
    assert r.headers["location"] == "/#/?page=" + r.headers["X-LAI-Page"]
    assert client.get("/api/plugins").status_code == 200
    client.post("/api/auth/logout")
    sub["v"] = "someone-else"
    r = client.get("/api/auth/oidc/start", follow_redirects=False)
    state = r.headers["location"].split("state=")[1].split("&")[0]
    r = client.get(f"/api/auth/oidc/callback?code=x&state={state}", follow_redirects=False)
    assert "oidc_not_linked" in r.headers["location"]

    # An existing link is never overwritten.
    sub["v"] = "user-123"
    r = client.get("/api/auth/oidc/start", follow_redirects=False)
    state = r.headers["location"].split("state=")[1].split("&")[0]
    client.get(f"/api/auth/oidc/callback?code=x&state={state}", follow_redirects=False)
    assert client.post("/api/auth/oidc/link", json={"password": "long enough pw"}).status_code == 409

    # With MFA on, an SSO login still asks for the code.
    secret = client.post("/api/auth/totp/begin", json={"password": "long enough pw"}).json()["secret"]
    assert client.post("/api/auth/totp/confirm", json={"code": last_code(secret)}).status_code == 200
    client.post("/api/auth/logout")
    r = client.get("/api/auth/oidc/start", follow_redirects=False)
    state = r.headers["location"].split("state=")[1].split("&")[0]
    client.get(f"/api/auth/oidc/callback?code=x&state={state}", follow_redirects=False)
    assert client.get("/api/auth/status").json()["mfa_pending"] is True
    assert client.get("/api/plugins").status_code == 401
    assert client.post("/api/auth/mfa", json={"code": totp_now(secret)}).status_code == 200

    # "Sign out everywhere" removes the SSO link (it may have been made with a stolen session).
    client.post("/api/auth/logout-all")
    r = client.get("/api/auth/oidc/start", follow_redirects=False)
    state = r.headers["location"].split("state=")[1].split("&")[0]
    assert (
        "oidc_not_linked"
        in client.get(f"/api/auth/oidc/callback?code=x&state={state}", follow_redirects=False).headers["location"]
    )

    # Metadata from another issuer, or a plain-http issuer, is refused.
    c.state.pop("oidc_meta", None)
    meta_issuer["v"] = "https://evil.example/"
    assert "oidc_unavailable" in client.get("/api/auth/oidc/start", follow_redirects=False).headers["location"]
    c.state.pop("oidc_meta", None)
    c.settings.oidc_issuer = "http://idp.example/app/"
    assert "oidc_unavailable" in client.get("/api/auth/oidc/start", follow_redirects=False).headers["location"]


def test_security_headers(client, settings):
    r = client.get("/")
    h = r.headers
    assert h["x-content-type-options"] == "nosniff" and h["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in h["content-security-policy"] and "object-src 'none'" in h["content-security-policy"]
    assert "camera=()" in h["permissions-policy"] and h["referrer-policy"] == "same-origin"
    assert "strict-transport-security" not in h  # HSTS only when LAI_HSTS is on (a proxy usually sets it)
    settings.hsts = True
    assert "max-age=" in client.get("/").headers["strict-transport-security"]


def test_error_codes_translated():
    """Every error code the API can return has an English and a Dutch message."""
    import glob
    import json
    import re

    codes = set()
    for f in glob.glob("lokaleai/**/*.py", recursive=True):
        s = open(f).read()
        codes |= set(re.findall(r'HTTPException\(\s*\d+\s*,\s*(?:detail=)?["\']([a-z_0-9]+)["\']', s))
        codes |= set(re.findall(r'"(?:detail|error)":\s*"([a-z_0-9]+)"', s))
    codes |= {"bad_value", "invalid_input", "not_found", "network"}
    for lang in ("en", "nl"):
        d = json.load(open(f"lokaleai/static/i18n/{lang}.json"))
        missing = sorted(c for c in codes if f"err.{c}" not in d)
        assert not missing, (lang, missing)


def test_rate_limit_ignores_spaces_and_counts_per_ip(client):
    setup_admin(client, "admin", "long enough pw")
    client.post("/api/auth/logout")
    names = ["admin", " admin", "admin ", "\tadmin", "admin\t", " admin ", "  admin", "admin  ", "\nadmin"]
    codes = [client.post("/api/auth/login", json={"username": n, "password": "x"}).status_code for n in names]
    assert codes[-1] == 429  # one account, whatever the spaces
    from lokaleai import auth

    auth._FAILS.clear()
    codes = [client.post("/api/auth/login", json={"username": f"u{i}", "password": "x"}).status_code for i in range(32)]
    assert codes[-1] == 429  # many names from one IP
    auth._FAILS.clear()


def test_sessions_are_hashed_and_end_on_password_change(admin):
    from lokaleai.context import SESSION_COOKIE

    raw = admin.cookies.get(SESSION_COOKIE)
    assert raw and not admin.ctx.db.one("SELECT 1 FROM sessions WHERE token=?", (raw,))
    other = admin.ctx.db.one("SELECT user_id FROM sessions")["user_id"]
    admin.ctx.db.execute("INSERT INTO sessions(token,user_id,expires,mfa_ok) VALUES('other',?,9e12,1)", (other,))
    r = admin.post("/api/auth/password", json={"current": "correct horse battery", "new": "another long password"})
    assert r.status_code == 200
    assert not admin.ctx.db.one("SELECT 1 FROM sessions WHERE token='other'")
    assert admin.get("/api/plugins").status_code == 200  # this session stays


def test_user_admin_actions(admin):
    c = admin
    assert c.post("/api/users", json={"username": "bob", "password": "bob-wachtwoord", "role": "viewer"}).status_code == 200
    assert c.post("/api/users", json={"username": "b ob", "password": "bob-wachtwoord", "role": "viewer"}).status_code == 422
    users = {u["username"]: u for u in c.get("/api/users").json()}
    assert users["admin"]["self"] and not users["bob"]["self"]
    bob = users["bob"]["id"]
    assert c.post(f"/api/users/{bob}/role", json={"role": "admin"}).status_code == 200
    me = users["admin"]["id"]
    assert c.post(f"/api/users/{me}/reset-mfa").status_code == 400
    assert c.post(f"/api/users/{bob}/reset-mfa").status_code == 200
    assert c.post(f"/api/users/{bob}/password", json={"password": "nieuw-wachtwoord"}).status_code == 200
    assert c.post(f"/api/users/{bob}/role", json={"role": "viewer"}).status_code == 200
    assert c.delete("/api/users/9999").status_code == 404


def test_totp_replace_needs_password(admin):
    assert admin.post("/api/auth/totp/begin", json={"password": "wrong"}).status_code == 400
    assert admin.post("/api/auth/totp/begin", json={"password": "correct horse battery"}).status_code == 200


def test_cli_reset_mfa(admin, monkeypatch, capsys):
    from lokaleai.main import admin_cli

    monkeypatch.setenv("LAI_DATA_DIR", str(admin.ctx.settings.data_dir))
    assert admin_cli(["reset-mfa", "admin"]) == 0
    assert admin.ctx.db.one("SELECT totp_enabled FROM users WHERE username='admin'")["totp_enabled"] == 0
    assert admin_cli(["reset-mfa", "nobody"]) == 1


def test_update_dir_outside_data_dir(tmp_path, monkeypatch):
    """The root-written update log/status must not live in the app's own data dir on a real install."""
    from lokaleai.config import Settings

    monkeypatch.setenv("LAI_UPDATE_DIR", str(tmp_path / "upd"))
    s = Settings()
    s.data_dir = tmp_path / "data"
    assert s.update_log.parent == tmp_path / "upd" and s.update_status.parent == tmp_path / "upd"
    monkeypatch.delenv("LAI_UPDATE_DIR")
    assert s.update_dir in (s.data_dir, __import__("pathlib").Path("/var/lib/lokale-ai-update"))


def test_mfa_seed_sealed_and_forced_password_change(client, settings):
    from lokaleai.auth import bootstrap_admin, seal_seeds
    from lokaleai.security import needs_rehash

    c = client.ctx
    c.settings.admin_user, c.settings.admin_password = "boot", "installer pw 123"
    bootstrap_admin(c)
    # The installer's password must be replaced before anything else works.
    assert client.post("/api/auth/login", json={"username": "boot", "password": "installer pw 123"}).status_code == 200
    assert client.get("/api/auth/status").json()["user"]["must_change_pw"] is True
    assert client.get("/api/plugins").json()["detail"] == "password_change_required"
    r = client.post("/api/auth/password", json={"current": "installer pw 123", "new": "installer pw 123"})
    assert r.status_code == 400
    assert client.post("/api/auth/password", json={"current": "installer pw 123", "new": "a fresh password"}).status_code == 200
    assert client.get("/api/plugins").status_code == 200

    # MFA seed: stored sealed when a key is set; older plain seeds are sealed at start.
    secret = client.post("/api/auth/totp/begin", json={"password": "a fresh password"}).json()["secret"]
    assert client.post("/api/auth/totp/confirm", json={"code": last_code(secret)}).status_code == 200
    # Without LAI_SECRET_KEY a key file in the data dir is used.
    stored = c.db.one("SELECT totp_secret FROM users WHERE username='boot'")["totp_secret"]
    keyfile = c.settings.data_dir / "secret.key"
    assert stored.startswith("enc1:") and keyfile.stat().st_mode & 0o077 == 0
    # An old plain seed, and one sealed with an earlier key, are sealed with the current key at start.
    c.settings.secret_key = "k" * 43
    seal_seeds(c)
    c.settings.secret_key, c.settings.secret_key_old = "n" * 43, "k" * 43
    keyfile.unlink()
    seal_seeds(c)
    c.settings.secret_key_old = ""
    assert not keyfile.exists()
    from lokaleai.security import unseal

    assert unseal(c.db.one("SELECT totp_secret FROM users WHERE username='boot'")["totp_secret"], "n" * 43) == secret
    c.db.execute("UPDATE users SET totp_secret=?", (secret,))
    seal_seeds(c)
    stored = c.db.one("SELECT totp_secret FROM users WHERE username='boot'")["totp_secret"]
    assert stored.startswith("enc1:") and secret not in stored
    client.post("/api/auth/logout")
    client.post("/api/auth/login", json={"username": "boot", "password": "a fresh password"})
    assert client.post("/api/auth/mfa", json={"code": totp_now(secret)}).status_code == 200
    assert needs_rehash("scrypt$1024$8$1$x$y") and not needs_rehash(c.db.one("SELECT pw_hash FROM users")["pw_hash"])
