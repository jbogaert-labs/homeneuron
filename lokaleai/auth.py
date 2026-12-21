"""Local login with TOTP, user management, and optional OIDC that links to existing accounts."""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import secrets
import sqlite3
import threading
import time
from urllib.parse import urlencode, urlparse

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from .context import (
    Context,
    User,
    client_ip,
    ctx,
    current_user,
    optional_user,
    require_admin,
    session_cookie,
    session_cookie_name,
)
from .security import (
    hash_password,
    needs_rehash,
    new_totp_secret,
    seal,
    token_hash,
    totp_counter,
    totp_uri,
    unseal,
    verify_password,
)

log = logging.getLogger("lokaleai.auth")
router = APIRouter(prefix="/api/auth", tags=["auth"])
users_router = APIRouter(prefix="/api/users", tags=["users"])

OIDC_COOKIE = "lai_oidc"
USERNAME_PATTERN = r"^[^\s<>\"'&]{1,64}$"

_FAILS: dict[str, list[float]] = {}
_FAIL_WINDOW = 300
_MAX_FAILS = 8  # per account (and per IP + account)
_MAX_FAILS_IP = 30  # per IP over all accounts
_FAILS_LOCK = threading.Lock()
_SETUP_LOCK = threading.Lock()
_DUMMY_HASH = hash_password("not-a-real-password")


def _norm(username: str) -> str:
    return (username or "").strip()


def _rate_limited(key: str, limit: int = _MAX_FAILS) -> bool:
    now = time.time()
    with _FAILS_LOCK:
        fails = [t for t in _FAILS.get(key, []) if now - t < _FAIL_WINDOW]
        if fails:
            _FAILS[key] = fails
        else:
            _FAILS.pop(key, None)
        return len(fails) >= limit


def _fail(*keys: str) -> None:
    now = time.time()
    with _FAILS_LOCK:
        if len(_FAILS) > 20000:  # many distinct keys: drop the expired ones first, then the oldest
            for k in [k for k, v in _FAILS.items() if not v or now - v[-1] >= _FAIL_WINDOW]:
                _FAILS.pop(k, None)
            while len(_FAILS) > 20000:
                _FAILS.pop(next(iter(_FAILS)))
        for key in keys:
            _FAILS.setdefault(key, []).append(now)


def _seed(c: Context, row) -> str | None:
    """The user's TOTP seed, unsealed. None when it cannot be read (e.g. LAI_SECRET_KEY changed)."""
    try:
        return unseal(row["totp_secret"], c.settings.secret_key)
    except (ValueError, TypeError):
        log.error("MFA seed of a user cannot be unsealed: check LAI_SECRET_KEY (or reset MFA with the admin CLI)")
        return None


def seal_plain_seeds(c: Context) -> None:
    """Seal MFA seeds stored by older versions once a key is set."""
    if not c.settings.secret_key:
        return
    for r in c.db.all("SELECT id,totp_secret FROM users WHERE totp_secret IS NOT NULL AND totp_secret NOT LIKE 'enc1:%'"):
        c.db.execute("UPDATE users SET totp_secret=? WHERE id=?", (seal(r["totp_secret"], c.settings.secret_key), r["id"]))


def bootstrap_admin(c: Context) -> None:
    s = c.settings
    if s.admin_user and s.admin_password and not c.db.one("SELECT 1 FROM users LIMIT 1"):
        c.db.execute(
            "INSERT INTO users(username,pw_hash,role,created,must_change_pw) VALUES(?,?,?,?,1)",
            (_norm(s.admin_user), hash_password(s.admin_password), "admin", time.time()),
        )
        c.db.audit("system", "bootstrap_admin", {"username": s.admin_user})


def ensure_setup_token(c: Context) -> str | None:
    """Without any user, the first-run page asks for a one-time token from the log or the data dir,
    so nobody else on the network can claim the admin account first."""
    f = c.settings.setup_token_file
    if c.db.one("SELECT 1 FROM users LIMIT 1"):
        f.unlink(missing_ok=True)
        c.state.pop("setup_token", None)
        return None
    token = c.state.get("setup_token")
    if not token:
        try:
            token = f.read_text().strip()
        except OSError:
            token = ""
        if not token:
            token = secrets.token_urlsafe(12)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(token + "\n")
            f.chmod(0o600)
        c.state["setup_token"] = token
    if os.environ.get("INVOCATION_ID"):
        # Under systemd the journal is readable by more than root: only say where the token is.
        log.warning("No users yet. The setup token for the first admin is in %s", f)
    else:  # e.g. Docker: `docker logs` is the usual way to read it
        log.warning("No users yet. Setup token for the first admin: %s (also in %s)", token, f)
    return token


def _new_session(c: Context, response: Response, user_id: int, mfa_ok: bool) -> None:
    token = secrets.token_urlsafe(32)
    expires = time.time() + c.settings.session_hours * 3600
    c.db.execute(
        "INSERT INTO sessions(token,user_id,expires,mfa_ok) VALUES(?,?,?,?)", (token_hash(token), user_id, expires, int(mfa_ok))
    )
    response.set_cookie(
        session_cookie_name(c.settings),
        token,
        max_age=c.settings.session_hours * 3600,
        httponly=True,
        samesite="lax",
        secure=c.settings.secure_cookies,
        path="/",
    )


def _session_hash(request: Request) -> str:
    return token_hash(session_cookie(request) or "")


class LoginIn(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)


class SetupIn(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)
    token: str = Field(default="", max_length=64)


class CodeIn(BaseModel):
    code: str = Field(max_length=12)


class ReauthIn(BaseModel):
    password: str = Field(default="", max_length=256)


@router.get("/status")
def status(request: Request, c: Context = Depends(ctx)):
    from . import __version__

    user = optional_user(request)
    needs_setup = c.db.one("SELECT 1 FROM users LIMIT 1") is None
    return {
        "version": __version__,
        "needs_setup": needs_setup,
        "setup_token": needs_setup and bool(c.state.get("setup_token")),
        "oidc": {"enabled": c.settings.oidc_enabled, "label": c.settings.oidc_label},
        "user": user.public() if user and (user.mfa_ok or not user.totp_enabled) else None,
        "mfa_pending": bool(user and user.totp_enabled and not user.mfa_ok),
    }


@router.post("/setup")
def setup(body: SetupIn, request: Request, response: Response, c: Context = Depends(ctx)):
    """First-run: create the first admin. Only works while there are no users, with the setup token."""
    import re

    with _SETUP_LOCK:
        if c.db.one("SELECT 1 FROM users LIMIT 1"):
            raise HTTPException(409, "already_set_up")
        want = c.state.get("setup_token")
        if want and not secrets.compare_digest(body.token.strip().encode()[:200], want.encode()):
            _fail(f"ip:{client_ip(request)}")
            raise HTTPException(403, "bad_setup_token")
        username = _norm(body.username)
        if not re.match(USERNAME_PATTERN, username):
            raise HTTPException(400, "bad_username")
        if len(body.password) < 10:
            raise HTTPException(400, "password_too_short")
        cur = c.db.execute(
            "INSERT INTO users(username,pw_hash,role,created) VALUES(?,?,?,?)",
            (username, hash_password(body.password), "admin", time.time()),
        )
        c.db.audit(username, "setup_admin", {"ip": client_ip(request)})
        ensure_setup_token(c)  # removes the token
    _new_session(c, response, cur.lastrowid, mfa_ok=True)
    return {"ok": True}


@router.post("/login")
def login(body: LoginIn, request: Request, response: Response, c: Context = Depends(ctx)):
    ip = client_ip(request)
    username = _norm(body.username)
    acct_key, ip_key = f"acct:{username.lower()}", f"ip:{ip}"
    if (
        _rate_limited(ip_key, _MAX_FAILS_IP)
        or _rate_limited(f"{ip}:{username.lower()}")
        or _rate_limited(acct_key, 3 * _MAX_FAILS)
    ):
        raise HTTPException(429, "too_many_attempts")
    row = c.db.one("SELECT id,pw_hash,totp_enabled FROM users WHERE username=?", (username,))
    if row is None:
        verify_password(body.password, _DUMMY_HASH)  # same timing for unknown users
    if row is None or not verify_password(body.password, row["pw_hash"]):
        _fail(ip_key, f"{ip}:{username.lower()}", acct_key)
        c.db.audit(username[:64], "login_failed", {"ip": ip})
        raise HTTPException(401, "invalid_credentials")
    if needs_rehash(row["pw_hash"]):  # older, cheaper hash: upgrade it now that the password is known
        c.db.execute("UPDATE users SET pw_hash=? WHERE id=?", (hash_password(body.password), row["id"]))
    _new_session(c, response, row["id"], mfa_ok=not row["totp_enabled"])
    c.db.audit(username, "login", {"ip": ip})
    return {"mfa_required": bool(row["totp_enabled"])}


@router.post("/mfa")
def mfa(body: CodeIn, request: Request, c: Context = Depends(ctx)):
    user = optional_user(request)
    if user is None:
        raise HTTPException(401, "login_required")
    key = f"mfa:{user.id}"
    if _rate_limited(key):
        raise HTTPException(429, "too_many_attempts")
    row = c.db.one("SELECT totp_secret,totp_last FROM users WHERE id=?", (user.id,))
    seed = _seed(c, row) if row and row["totp_secret"] else None
    step = totp_counter(seed, body.code, after=row["totp_last"] or 0) if seed else None
    if step is None:
        _fail(key)
        c.db.audit(user.username, "mfa_failed", {"ip": client_ip(request)})
        raise HTTPException(401, "invalid_code")
    c.db.execute("UPDATE users SET totp_last=? WHERE id=?", (step, user.id))
    c.db.execute("UPDATE sessions SET mfa_ok=1 WHERE token=?", (_session_hash(request),))
    return {"ok": True}


@router.post("/logout")
def logout(request: Request, response: Response, c: Context = Depends(ctx)):
    c.db.execute("DELETE FROM sessions WHERE token=?", (_session_hash(request),))
    response.delete_cookie(session_cookie_name(c.settings), path="/", secure=c.settings.secure_cookies)
    return {"ok": True}


@router.post("/logout-all")
def logout_all(request: Request, response: Response, user: User = Depends(current_user), c: Context = Depends(ctx)):
    c.db.execute("DELETE FROM sessions WHERE user_id=?", (user.id,))
    # "Sign out everywhere" is the answer to a stolen session: an SSO link made with it must not survive.
    _drop_oidc_link(c, user, "logout_all")
    c.db.audit(user.username, "logout_all")
    response.delete_cookie(session_cookie_name(c.settings), path="/", secure=c.settings.secure_cookies)
    return {"ok": True}


def _check_password(c: Context, user: User, password: str) -> None:
    key = f"reauth:{user.id}"
    if _rate_limited(key):
        raise HTTPException(429, "too_many_attempts")
    row = c.db.one("SELECT pw_hash FROM users WHERE id=?", (user.id,))
    if not row or not verify_password(password, row["pw_hash"]):
        _fail(key)
        raise HTTPException(400, "invalid_credentials")


@router.post("/totp/begin")
def totp_begin(body: ReauthIn | None = None, user: User = Depends(current_user), c: Context = Depends(ctx)):
    # Setting up or replacing an authenticator needs the password: a stolen session alone is not enough.
    _check_password(c, user, (body or ReauthIn()).password)
    secret = new_totp_secret()
    c.state.setdefault("totp_pending", {})[user.id] = (secret, time.time())
    return {"secret": secret, "uri": totp_uri(secret, user.username)}


@router.post("/totp/confirm")
def totp_confirm(body: CodeIn, request: Request, user: User = Depends(current_user), c: Context = Depends(ctx)):
    pending = c.state.get("totp_pending", {}).pop(user.id, None)
    step = totp_counter(pending[0], body.code) if pending and time.time() - pending[1] <= 600 else None
    if step is None:
        raise HTTPException(400, "invalid_code")
    c.db.execute(
        "UPDATE users SET totp_secret=?, totp_enabled=1, totp_last=? WHERE id=?",
        (seal(pending[0], c.settings.secret_key), step, user.id),
    )
    c.db.execute("UPDATE sessions SET mfa_ok=1 WHERE token=?", (_session_hash(request),))
    c.db.audit(user.username, "totp_enabled")
    return {"ok": True}


class PasswordIn(BaseModel):
    current: str = Field(max_length=256)
    new: str = Field(min_length=10, max_length=256)


@router.post("/password")
def change_password(body: PasswordIn, request: Request, user: User = Depends(current_user), c: Context = Depends(ctx)):
    _check_password(c, user, body.current)
    if secrets.compare_digest(body.new, body.current):
        raise HTTPException(400, "password_unchanged")
    c.db.execute("UPDATE users SET pw_hash=?, must_change_pw=0 WHERE id=?", (hash_password(body.new), user.id))
    # Other sessions (another browser, a stolen cookie) end with the old password.
    c.db.execute("DELETE FROM sessions WHERE user_id=? AND token<>?", (user.id, _session_hash(request)))
    unlinked = _drop_oidc_link(c, user, "password_changed")
    c.db.audit(user.username, "password_changed")
    return {"ok": True, "oidc_unlinked": unlinked}


def _drop_oidc_link(c: Context, user: User, why: str) -> bool:
    """Remove the SSO link (it may have been made with a stolen session). Linking again needs the password."""
    row = c.db.one("SELECT oidc_sub FROM users WHERE id=?", (user.id,))
    if not row or not row["oidc_sub"]:
        return False
    c.db.execute("UPDATE users SET oidc_sub=NULL WHERE id=?", (user.id,))
    c.db.audit(user.username, "oidc_unlinked", {"reason": why})
    return True


# ---------------------------------------------------------------- OIDC ----
async def _oidc_meta(c: Context) -> dict:
    meta = c.state.get("oidc_meta")
    if meta and time.time() - meta["_at"] < 3600:
        return meta
    issuer = c.settings.oidc_issuer.rstrip("/")
    if not _secure_url(issuer):
        raise ValueError("OIDC issuer must use https")
    r = await c.http.get(issuer + "/.well-known/openid-configuration", timeout=10)
    r.raise_for_status()
    meta = r.json()
    if not isinstance(meta, dict) or not all(
        isinstance(meta.get(k), str) for k in ("authorization_endpoint", "token_endpoint", "userinfo_endpoint")
    ):
        raise ValueError("incomplete OIDC metadata")
    if str(meta.get("issuer", "")).rstrip("/") != issuer:
        raise ValueError("OIDC issuer in the metadata does not match LAI_OIDC_ISSUER")
    if not all(_secure_url(meta[k]) for k in ("authorization_endpoint", "token_endpoint", "userinfo_endpoint")):
        raise ValueError("OIDC endpoints must use https")
    meta["_at"] = time.time()
    c.state["oidc_meta"] = meta
    return meta


def _secure_url(url: str) -> bool:
    """https, or plain http to this machine only (a local identity provider for tests)."""
    u = urlparse(url)
    return u.scheme == "https" or (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1"))


def _redirect_uri(request: Request, c: Context) -> str:
    # Never derived from the Host header when a public URL is set (it always should be with SSO on).
    base = c.settings.public_url.rstrip("/") or str(request.base_url).rstrip("/")
    return base + "/api/auth/oidc/callback"


MAX_PENDING = 200


class LinkIn(BaseModel):
    password: str = Field(default="", max_length=256)
    code: str = Field(default="", max_length=12)


@router.post("/oidc/link")
def oidc_link(body: LinkIn, request: Request, user: User = Depends(current_user), c: Context = Depends(ctx)):
    """Step 1 of linking SSO: a POST (CSRF header) with the password, and the MFA code when MFA is on.
    Returns a one-time start URL for this browser. An existing link is never overwritten."""
    if not c.settings.oidc_enabled:
        raise HTTPException(404, "oidc_disabled")
    row = c.db.one("SELECT oidc_sub,totp_secret,totp_enabled,totp_last FROM users WHERE id=?", (user.id,))
    if row and row["oidc_sub"]:
        raise HTTPException(409, "oidc_already_linked")
    _check_password(c, user, body.password)
    if row and row["totp_enabled"]:
        seed = _seed(c, row)
        step = totp_counter(seed, body.code, after=row["totp_last"] or 0) if seed else None
        if step is None:
            _fail(f"reauth:{user.id}")
            raise HTTPException(400, "invalid_code")
        c.db.execute("UPDATE users SET totp_last=? WHERE id=?", (step, user.id))
    ticket = secrets.token_urlsafe(24)
    tickets = c.state.setdefault("oidc_link_tickets", {})
    for k in [k for k, v in tickets.items() if time.time() - v[1] > 120]:
        tickets.pop(k, None)
    tickets[ticket] = (user.id, time.time(), _session_hash(request))
    return {"url": "/api/auth/oidc/start?" + urlencode({"ticket": ticket})}


def _login_error(code: str) -> RedirectResponse:
    resp = RedirectResponse(f"/#/login?error={code}")
    resp.delete_cookie(OIDC_COOKIE, path="/api/auth/oidc")
    return resp


@router.get("/oidc/start")
async def oidc_start(request: Request, ticket: str = "", c: Context = Depends(ctx)):
    if not c.settings.oidc_enabled:
        raise HTTPException(404, "oidc_disabled")
    link_user = None
    if ticket:
        # Linking only with a fresh ticket from POST /oidc/link, used once, by the same session that asked for it.
        t = c.state.get("oidc_link_tickets", {}).pop(ticket, None)
        link_user = optional_user(request)
        if (
            not t
            or time.time() - t[1] > 120
            or link_user is None
            or link_user.id != t[0]
            or not secrets.compare_digest(t[2], _session_hash(request))
        ):
            return RedirectResponse("/#/account?error=oidc_state")
    try:
        meta = await _oidc_meta(c)
    except Exception as exc:  # noqa: BLE001
        log.warning("OIDC metadata not available: %s", exc)
        return _login_error("oidc_unavailable")
    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    pend = c.state.setdefault("oidc_pending", {})
    for k in [k for k, v in pend.items() if time.time() - v["at"] > 600]:
        pend.pop(k, None)
    while len(pend) >= MAX_PENDING:  # bounded: drop the oldest
        pend.pop(next(iter(pend)))
    pend[state] = {"verifier": verifier, "at": time.time(), "link_user": link_user.id if link_user else None}
    params = {
        "response_type": "code",
        "client_id": c.settings.oidc_client_id,
        "redirect_uri": _redirect_uri(request, c),
        "scope": "openid profile email",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    resp = RedirectResponse(meta["authorization_endpoint"] + "?" + urlencode(params))
    # The state is bound to this browser: a callback link started by someone else is refused.
    resp.set_cookie(
        OIDC_COOKIE, state, max_age=600, httponly=True, samesite="lax", secure=c.settings.secure_cookies, path="/api/auth/oidc"
    )
    return resp


@router.get("/oidc/callback")
async def oidc_callback(request: Request, code: str = "", state: str = "", error: str = "", c: Context = Depends(ctx)):
    pend = c.state.get("oidc_pending", {}).pop(state, None)
    if error:
        return _login_error("oidc_denied")
    cookie = request.cookies.get(OIDC_COOKIE) or ""
    if not pend or not code or not secrets.compare_digest(cookie, state):
        return _login_error("oidc_state")
    try:
        meta = await _oidc_meta(c)
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _redirect_uri(request, c),
            "client_id": c.settings.oidc_client_id,
            "code_verifier": pend["verifier"],
        }
        if c.settings.oidc_client_secret:  # confidential client; public clients rely on PKCE alone
            form["client_secret"] = c.settings.oidc_client_secret
        tok = await c.http.post(meta["token_endpoint"], data=form, timeout=10)
        if tok.status_code != 200:
            return _login_error("oidc_token")
        access = (tok.json() or {}).get("access_token", "")
        info = await c.http.get(meta["userinfo_endpoint"], headers={"Authorization": f"Bearer {access}"}, timeout=10)
        sub = (info.json() or {}).get("sub") if info.status_code == 200 else None
    except Exception as exc:  # noqa: BLE001
        log.warning("OIDC login failed: %s", exc)
        return _login_error("oidc_unavailable")
    if not sub:
        return _login_error("oidc_userinfo")
    if pend["link_user"]:
        # Explicit link from a logged-in local account (the same one that started it). Never creates accounts.
        user = optional_user(request)
        if user is None or user.id != pend["link_user"]:
            return _login_error("oidc_state")
        try:
            cur = c.db.execute("UPDATE users SET oidc_sub=? WHERE id=? AND oidc_sub IS NULL", (str(sub), user.id))
            if getattr(cur, "rowcount", 1) == 0:
                raise sqlite3.IntegrityError("already linked")
        except sqlite3.IntegrityError:
            resp = RedirectResponse("/#/account?error=oidc_in_use")
            resp.delete_cookie(OIDC_COOKIE, path="/api/auth/oidc")
            return resp
        c.db.audit(user.username, "oidc_linked")
        resp = RedirectResponse("/#/account?linked=1")
        resp.delete_cookie(OIDC_COOKIE, path="/api/auth/oidc")
        return resp
    row = c.db.one("SELECT id,username,totp_enabled FROM users WHERE oidc_sub=?", (str(sub),))
    if row is None:
        return _login_error("oidc_not_linked")
    resp = RedirectResponse("/#/")
    resp.delete_cookie(OIDC_COOKIE, path="/api/auth/oidc")
    # SSO counts as one factor: an account with MFA still enters its code, unless the operator chose to trust
    # the identity provider's own MFA (LAI_OIDC_TRUST_MFA=1).
    _new_session(c, resp, row["id"], mfa_ok=not row["totp_enabled"] or c.settings.oidc_trust_mfa)
    c.db.audit(row["username"], "login_oidc", {"ip": client_ip(request)})
    return resp


@router.post("/oidc/unlink")
def oidc_unlink(user: User = Depends(current_user), c: Context = Depends(ctx)):
    c.db.execute("UPDATE users SET oidc_sub=NULL WHERE id=?", (user.id,))
    c.db.audit(user.username, "oidc_unlinked")
    return {"ok": True}


# --------------------------------------------------------------- users ----
class NewUserIn(BaseModel):
    username: str = Field(pattern=USERNAME_PATTERN)
    password: str = Field(min_length=10, max_length=256)
    role: str = Field(pattern="^(admin|viewer)$")


class RoleIn(BaseModel):
    role: str = Field(pattern="^(admin|viewer)$")


class ResetPasswordIn(BaseModel):
    password: str = Field(min_length=10, max_length=256)


def _admins(c: Context) -> int:
    return c.db.one("SELECT COUNT(*) AS n FROM users WHERE role='admin'")["n"]


def _target(c: Context, user_id: int):
    row = c.db.one("SELECT id,username,role FROM users WHERE id=?", (user_id,))
    if row is None:
        raise HTTPException(404, "unknown_user")
    return row


@users_router.get("")
def list_users(admin: User = Depends(require_admin), c: Context = Depends(ctx)):
    rows = c.db.all("SELECT id,username,role,totp_enabled,oidc_sub IS NOT NULL AS linked FROM users ORDER BY id")
    return [dict(r) | {"self": r["id"] == admin.id} for r in rows]


@users_router.post("")
def add_user(body: NewUserIn, admin: User = Depends(require_admin), c: Context = Depends(ctx)):
    username = _norm(body.username)
    # "Admin" and "admin" would be two accounts that look the same in the audit log: one is enough.
    if c.db.one("SELECT 1 FROM users WHERE username=? COLLATE NOCASE", (username,)):
        raise HTTPException(409, "user_exists")
    c.db.execute(
        "INSERT INTO users(username,pw_hash,role,created) VALUES(?,?,?,?)",
        (username, hash_password(body.password), body.role, time.time()),
    )
    c.db.audit(admin.username, "user_added", {"username": username, "role": body.role})
    return {"ok": True}


@users_router.delete("/{user_id}")
def delete_user(user_id: int, admin: User = Depends(require_admin), c: Context = Depends(ctx)):
    if user_id == admin.id:
        raise HTTPException(400, "cannot_delete_self")
    row = _target(c, user_id)
    c.db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
    c.db.execute("DELETE FROM users WHERE id=?", (user_id,))
    c.db.audit(admin.username, "user_deleted", {"username": row["username"]})
    return {"ok": True}


@users_router.post("/{user_id}/role")
def set_role(user_id: int, body: RoleIn, admin: User = Depends(require_admin), c: Context = Depends(ctx)):
    row = _target(c, user_id)
    if row["role"] == "admin" and body.role != "admin" and (user_id == admin.id or _admins(c) <= 1):
        raise HTTPException(400, "last_admin")
    c.db.execute("UPDATE users SET role=? WHERE id=?", (body.role, user_id))
    c.db.audit(admin.username, "user_role", {"username": row["username"], "role": body.role})
    return {"ok": True}


@users_router.post("/{user_id}/reset-mfa")
def reset_mfa(user_id: int, admin: User = Depends(require_admin), c: Context = Depends(ctx)):
    """For a lost phone: the user sets up MFA again after the next login."""
    if user_id == admin.id:
        raise HTTPException(400, "cannot_reset_self")
    row = _target(c, user_id)
    c.db.execute("UPDATE users SET totp_secret=NULL, totp_enabled=0, totp_last=0 WHERE id=?", (user_id,))
    c.db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
    c.db.audit(admin.username, "user_mfa_reset", {"username": row["username"]})
    return {"ok": True}


@users_router.post("/{user_id}/password")
def reset_password(user_id: int, body: ResetPasswordIn, admin: User = Depends(require_admin), c: Context = Depends(ctx)):
    if user_id == admin.id:
        raise HTTPException(400, "cannot_reset_self")
    row = _target(c, user_id)
    c.db.execute("UPDATE users SET pw_hash=?, must_change_pw=1 WHERE id=?", (hash_password(body.password), user_id))
    c.db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
    c.db.audit(admin.username, "user_password_reset", {"username": row["username"]})
    return {"ok": True}
