"""Local login with TOTP, user management, and optional OIDC that links to existing accounts."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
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
    PAGE_HEADER,
    PAGE_SESSION,
    Context,
    User,
    client_ip,
    ctx,
    current_user,
    optional_user,
    page_key,
    require_admin,
    server_key,
    session_cookie,
    session_cookie_name,
)
from .db import DB
from .qr import qr_path
from .security import (
    Busy,
    hash_password,
    needs_rehash,
    new_totp_secret,
    same_text,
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
OIDC_MAX_AGE = 600
DEVICE_COOKIE = "lai_device"
DEVICE_DAYS = 180
USERNAME_PATTERN = r"^[^\s<>\"'&]{1,64}$"

_FAILS: dict[str, list[float]] = {}
_FAIL_WINDOW = 300
_MAX_FAILS = 8  # per account (and per IP + account)
_MAX_FAILS_IP = 30  # per IP over all accounts
_FAILS_LOCK = threading.Lock()
_SETUP_LOCK = threading.Lock()
_TOTP_LOCK = threading.Lock()
TOTP_SETUP_S = 600
TOTP_SETUP_TRIES = 5
_DUMMY: list[str] = []


def _check_nobody(password: str) -> bool:
    """The same work as a real password check, for a user that does not exist. Always False. The hash to compare
    with is made on first use (one hash, just like a check), not at import: that cost 128 MB at every start."""
    if _DUMMY:
        verify_password(password, _DUMMY[0])
    else:
        _DUMMY.append(hash_password(secrets.token_urlsafe(16)))
    return False


def find_user(db: DB, username: str):
    """The account with this name. Capitals do not matter, like when an account is made; databases from before that
    rule can hold names that differ only in capitals, so an exact match goes first."""
    rows = db.all("SELECT * FROM users WHERE username=? COLLATE NOCASE", (username,))
    exact = [r for r in rows if r["username"] == username]
    return exact[0] if exact else rows[0] if len(rows) == 1 else None


def _norm(username: str) -> str:
    return (username or "").strip()


class _Attempt:
    """One counted attempt. It counts as a failure from the start (so a burst of parallel requests cannot run
    past the limit) and is taken back with undo() when it succeeds or was never checked."""

    def __init__(self, *limits: tuple[str, int]):
        now = time.time()
        self.at, self.keys = now, [k for k, _ in limits]
        with _FAILS_LOCK:
            for key, limit in limits:
                fails = [t for t in _FAILS.get(key, []) if now - t < _FAIL_WINDOW]
                if fails:
                    _FAILS[key] = fails
                else:
                    _FAILS.pop(key, None)
                if len(fails) >= limit:
                    raise HTTPException(429, "too_many_attempts")
            _count(now, self.keys)

    def undo(self) -> None:
        with _FAILS_LOCK:
            for key in self.keys:
                fails = _FAILS.get(key, [])
                if self.at in fails:
                    fails.remove(self.at)
                if not fails:
                    _FAILS.pop(key, None)


def _count(now: float, keys: list[str]) -> None:
    """Add a failure for each key. The caller holds _FAILS_LOCK."""
    if len(_FAILS) > 20000:  # many distinct keys: drop the expired ones first, then the oldest
        for k in [k for k, v in _FAILS.items() if not v or now - v[-1] >= _FAIL_WINDOW]:
            _FAILS.pop(k, None)
        while len(_FAILS) > 20000:
            _FAILS.pop(next(iter(_FAILS)))
    for key in keys:
        _FAILS.setdefault(key, []).append(now)


# A browser that logged in to an account before carries a signed "known device" cookie. Its attempts have their
# own limit, so someone else's wrong passwords (from anywhere, or behind the same proxy address) cannot lock the
# owner out. The cookie gives no access by itself: it only selects which counter is used. It belongs to the password and
# the authenticator that were used: when one of them is changed or reset, a browser from before is no longer known.
def _device_mac(c: Context, user_id: int, nonce: str) -> str:
    row = c.db.one("SELECT pw_hash,totp_secret FROM users WHERE id=?", (user_id,))
    what = "|".join(str(x) for x in ("device", user_id, nonce, *(row or ())))
    return hmac.new(server_key(c).encode(), what.encode(), hashlib.sha256).hexdigest()


def _known_device(c: Context, request: Request, user_id: int) -> str | None:
    """The device id when this browser holds a valid cookie for this account."""
    uid, _, rest = (request.cookies.get(DEVICE_COOKIE) or "").partition(".")
    nonce, _, mac = rest.partition(".")
    if nonce and uid == str(user_id) and same_text(mac, _device_mac(c, user_id, nonce)):
        return token_hash(nonce)
    return None


def _remember_device(c: Context, request: Request, response: Response, user_id: int) -> None:
    if _known_device(c, request, user_id):
        return
    nonce = secrets.token_urlsafe(16)
    response.set_cookie(
        DEVICE_COOKIE,
        f"{user_id}.{nonce}.{_device_mac(c, user_id, nonce)}",
        max_age=DEVICE_DAYS * 86400,
        httponly=True,
        samesite="lax",
        secure=c.settings.secure_cookies,
        path="/api/auth",
    )


def _seed(c: Context, row) -> str | None:
    """The user's TOTP seed, unsealed. None when it cannot be read (e.g. LAI_SECRET_KEY changed)."""
    for key in c.settings.seal_keys() or [""]:
        try:
            return unseal(row["totp_secret"], key)
        except (ValueError, TypeError):
            continue
    log.error("MFA seed of a user cannot be unsealed: check LAI_SECRET_KEY (or reset MFA with the admin CLI)")
    return None


def seal_seeds(c: Context) -> None:
    """Seal MFA seeds with the current key: seeds stored in plain text by older versions, and seeds sealed with
    an earlier key (LAI_SECRET_KEY_OLD, or the key file from before LAI_SECRET_KEY was set)."""
    keys = c.settings.seal_keys()
    rows = c.db.all("SELECT id,totp_secret FROM users WHERE totp_secret IS NOT NULL")
    if not keys:
        if rows:
            log.warning("MFA seeds are stored unencrypted: set LAI_SECRET_KEY, or make the data directory writable")
        return
    for r in rows:
        try:
            if r["totp_secret"].startswith("enc1:"):
                unseal(r["totp_secret"], keys[0])
                continue
        except ValueError:
            pass
        seed = _seed(c, r)
        if seed:
            c.db.execute("UPDATE users SET totp_secret=? WHERE id=?", (seal(seed, keys[0]), r["id"]))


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
            f.touch(0o600)  # before the token is in it
            f.chmod(0o600)
            f.write_text(token + "\n")
        c.state["setup_token"] = token
    if os.environ.get("INVOCATION_ID"):
        # Under systemd the journal is readable by more than root: only say where the token is.
        log.warning("No users yet. The setup token for the first admin is in %s", f)
    else:  # e.g. Docker: `docker logs` is the usual way to read it
        log.warning("No users yet. Setup token for the first admin: %s (also in %s)", token, f)
    return token


def _keeps_key(request: Request) -> bool:
    return PAGE_HEADER in request.headers


def _new_token(page: bool) -> str:
    return (PAGE_SESSION if page else "") + secrets.token_urlsafe(32)


def _new_session(
    c: Context,
    response: Response,
    user_id: int,
    page: bool,
    still: tuple[str, str] | None = None,
    mfa_done: bool = False,
) -> bool:
    """Start a session. Only while the account exists and, with still=(column, value), has the value that was checked.
    Whether it needs a code follows from the account at this moment, unless the second factor is done already."""
    token = _new_token(page)
    expires = time.time() + c.settings.session_hours * 3600
    column, value = still or ("id", user_id)
    made = c.db.execute(
        "INSERT INTO sessions(token,user_id,expires,mfa_ok) "
        f"SELECT ?,id,?,(? OR NOT totp_enabled) FROM users WHERE id=? AND {column}=?",
        (token_hash(token), expires, int(mfa_done), user_id, value),
    )
    if made.rowcount != 1:
        return False
    _set_session_cookie(c, response, token)
    return True


def _renew_session(c: Context, request: Request, response: Response, mfa_done: bool = False) -> bool:
    """Give this browser's session a new token: whoever has the old one can no longer use it. The session does not last
    longer than before, and one that has ended in the meantime stays ended (False)."""
    token = _new_token(_keeps_key(request))
    renewed = c.db.execute(
        "UPDATE sessions SET token=?, mfa_ok=(mfa_ok OR ?) WHERE token=?",
        (token_hash(token), int(mfa_done), _session_hash(request)),
    )
    if renewed.rowcount != 1:
        return False
    _set_session_cookie(c, response, token)
    return True


def _set_session_cookie(c: Context, response: Response, token: str) -> None:
    response.set_cookie(
        session_cookie_name(c.settings),
        token,
        max_age=c.settings.session_hours * 3600,
        httponly=True,
        samesite="lax",
        secure=c.settings.secure_cookies,
        path="/",
    )
    if token.startswith(PAGE_SESSION):
        response.headers[PAGE_HEADER] = page_key(c, token)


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
    from . import __version__, appearance

    user = optional_user(request)
    needs_setup = c.db.one("SELECT 1 FROM users LIMIT 1") is None
    if needs_setup and not c.state.get("setup_token"):  # the users were removed from the database while the app runs
        with _SETUP_LOCK:
            ensure_setup_token(c)
    return {
        "version": __version__,
        "needs_setup": needs_setup,
        "setup_token": needs_setup,
        "oidc": {"enabled": c.settings.oidc_enabled, "label": c.settings.oidc_label},
        "user": user.public() if user and (user.mfa_ok or not user.totp_enabled) else None,
        "mfa_pending": bool(user and user.totp_enabled and not user.mfa_ok),
        # For the login page on a plain-HTTP address: a Secure cookie cannot work there, so it points elsewhere.
        "https_only": c.settings.secure_cookies,
        "public_url": c.settings.public_url if c.settings.secure_cookies else "",
        "tls_port": c.state.get("tls_port"),
        "appearance": appearance.public(c),
    }


@router.post("/setup")
def setup(body: SetupIn, request: Request, response: Response, c: Context = Depends(ctx)):
    """First-run: create the first admin. Only works while there are no users, with the setup token."""
    import re

    with _SETUP_LOCK:
        if c.db.one("SELECT 1 FROM users LIMIT 1"):
            raise HTTPException(409, "already_set_up")
        want = c.state.get("setup_token") or ensure_setup_token(c)
        attempt = _Attempt((f"setup:{client_ip(request)}", _MAX_FAILS))
        if not want or not secrets.compare_digest(body.token.strip().encode()[:200], want.encode()):
            raise HTTPException(403, "bad_setup_token")
        attempt.undo()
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
    _new_session(c, response, cur.lastrowid, page=_keeps_key(request))
    return {"ok": True}


@router.post("/login")
def login(body: LoginIn, request: Request, response: Response, c: Context = Depends(ctx)):
    ip = client_ip(request)
    username = _norm(body.username)
    name = username.lower()
    row = find_user(c.db, username)
    device = _known_device(c, request, row["id"]) if row else None
    if device:
        attempt = _Attempt((f"device:{device}", _MAX_FAILS))
    else:
        attempt = _Attempt((f"ip:{ip}", _MAX_FAILS_IP), (f"{ip}:{name}", _MAX_FAILS), (f"acct:{name}", 3 * _MAX_FAILS))
    try:
        # Same timing for unknown users.
        ok = verify_password(body.password, row["pw_hash"]) if row else _check_nobody(body.password)
    except Busy:
        attempt.undo()  # not checked, so not a failure
        raise
    if not ok:
        c.db.audit(username[:64], "login_failed", {"ip": ip})
        raise HTTPException(401, "invalid_credentials")
    pw_hash = row["pw_hash"]
    if needs_rehash(pw_hash):  # older, cheaper hash: upgrade it now that the password is known
        with contextlib.suppress(Busy):  # next login then
            new = hash_password(body.password)
            if c.db.execute("UPDATE users SET pw_hash=? WHERE id=? AND pw_hash=?", (new, row["id"], pw_hash)).rowcount:
                pw_hash = new
    if not _new_session(c, response, row["id"], page=_keeps_key(request), still=("pw_hash", pw_hash)):
        c.db.audit(username[:64], "login_failed", {"ip": ip})  # the account changed in the meantime
        raise HTTPException(401, "invalid_credentials")
    attempt.undo()
    if not row["totp_enabled"]:
        _remember_device(c, request, response, row["id"])
    c.db.audit(row["username"], "login", {"ip": ip})
    return {"mfa_required": bool(row["totp_enabled"])}


def _code_attempt(c: Context, request: Request, user: User) -> _Attempt:
    """One try of an MFA code. A browser that logged in before has its own limit here too: someone who only knows the
    password cannot lock the owner out with wrong codes."""
    known = "known-" if _known_device(c, request, user.id) else ""
    return _Attempt((f"{known}mfa:{user.id}", _MAX_FAILS))


def _use_code(c: Context, user: User, step: int) -> bool:
    """Store which code was used last. False when this one, or a later one, was stored already."""
    return c.db.execute("UPDATE users SET totp_last=? WHERE id=? AND totp_last<?", (step, user.id, step)).rowcount == 1


@router.post("/mfa")
def mfa(body: CodeIn, request: Request, response: Response, c: Context = Depends(ctx)):
    user = optional_user(request)
    if user is None:
        raise HTTPException(401, "login_required")
    attempt = _code_attempt(c, request, user)
    row = c.db.one("SELECT totp_secret,totp_last FROM users WHERE id=?", (user.id,))
    seed = _seed(c, row) if row and row["totp_secret"] else None
    if row and row["totp_secret"] and not seed:
        attempt.undo()  # no code can be right: say so instead of "wrong code"
        raise HTTPException(409, "mfa_seed_unreadable")
    step = totp_counter(seed, body.code, after=row["totp_last"] or 0) if seed else None
    if step is None or not _use_code(c, user, step):
        c.db.audit(user.username, "mfa_failed", {"ip": client_ip(request)})
        raise HTTPException(401, "invalid_code")
    attempt.undo()
    if not _renew_session(c, request, response, mfa_done=True):
        raise HTTPException(401, "login_required")
    _remember_device(c, request, response, user.id)
    return {"ok": True}


@router.post("/logout")
def logout(request: Request, response: Response, c: Context = Depends(ctx)):
    c.db.execute("DELETE FROM sessions WHERE token=?", (_session_hash(request),))
    response.delete_cookie(session_cookie_name(c.settings), path="/", secure=c.settings.secure_cookies)
    return {"ok": True}


@router.post("/logout-all")
def logout_all(request: Request, response: Response, user: User = Depends(current_user), c: Context = Depends(ctx)):
    _end_sessions(c, user, "logout_all")
    c.db.audit(user.username, "logout_all")
    response.delete_cookie(session_cookie_name(c.settings), path="/", secure=c.settings.secure_cookies)
    return {"ok": True}


def _check_password(c: Context, user: User, password: str) -> str:
    """Raises when the password is wrong. Returns the stored hash that it was compared with."""
    attempt = _Attempt((f"reauth:{user.id}", _MAX_FAILS))
    row = c.db.one("SELECT pw_hash FROM users WHERE id=?", (user.id,))
    try:
        ok = bool(row) and verify_password(password, row["pw_hash"])
    except Busy:
        attempt.undo()
        raise
    if not ok:
        raise HTTPException(400, "invalid_credentials")
    attempt.undo()
    return row["pw_hash"]


@router.post("/totp/begin")
def totp_begin(body: ReauthIn | None = None, user: User = Depends(current_user), c: Context = Depends(ctx)):
    # Setting up or replacing an authenticator needs the password: a stolen session alone is not enough.
    _check_password(c, user, (body or ReauthIn()).password)
    secret = new_totp_secret()
    c.state.setdefault("totp_pending", {})[user.id] = {"secret": secret, "at": time.time(), "tries": 0}
    uri = totp_uri(secret, user.username)
    return {"secret": secret, "uri": uri, "qr": qr_path(uri)}


@router.post("/totp/confirm")
def totp_confirm(
    body: CodeIn, request: Request, response: Response, user: User = Depends(current_user), c: Context = Depends(ctx)
):
    # A typo does not throw the new secret away: it stays for 10 minutes or 5 attempts, whichever comes first.
    waiting = c.state.setdefault("totp_pending", {})
    with _TOTP_LOCK:
        pending = waiting.get(user.id)
        if pending is None or time.time() - pending["at"] > TOTP_SETUP_S or pending["tries"] >= TOTP_SETUP_TRIES:
            waiting.pop(user.id, None)
            raise HTTPException(400, "totp_setup_expired")
        pending["tries"] += 1
        step = totp_counter(pending["secret"], body.code)
        if step is None:
            raise HTTPException(400, "invalid_code" if pending["tries"] < TOTP_SETUP_TRIES else "totp_setup_expired")
        waiting.pop(user.id, None)
    sealed = seal(pending["secret"], (c.settings.seal_keys() or [""])[0])
    with c.db.transaction() as tx:
        tx.execute("UPDATE users SET totp_secret=?, totp_enabled=1, totp_last=? WHERE id=?", (sealed, step, user.id))
        # Only this browser gave a code from the new authenticator. The others log in again, like after a new password.
        tx.execute("DELETE FROM sessions WHERE user_id=? AND token<>?", (user.id, _session_hash(request)))
    _renew_session(c, request, response, mfa_done=True)
    _remember_device(c, request, response, user.id)
    c.db.audit(user.username, "totp_enabled")
    return {"ok": True}


class PasswordIn(BaseModel):
    current: str = Field(max_length=256)
    new: str = Field(min_length=10, max_length=256)


@router.post("/password")
def change_password(
    body: PasswordIn, request: Request, response: Response, user: User = Depends(current_user), c: Context = Depends(ctx)
):
    checked = _check_password(c, user, body.current)
    if body.new == body.current:  # both from the same request: no timing to hide
        raise HTTPException(400, "password_unchanged")
    changed = c.db.execute(
        "UPDATE users SET pw_hash=?, must_change_pw=0 WHERE id=? AND pw_hash=?", (hash_password(body.new), user.id, checked)
    )
    if not changed.rowcount:  # changed in the meantime
        raise HTTPException(400, "invalid_credentials")
    # Other sessions (another browser) end with the old password, and so does a copy of this browser's cookie.
    unlinked = _end_sessions(c, user, "password_changed", keep=_session_hash(request))
    _renew_session(c, request, response)
    _remember_device(c, request, response, user.id)
    c.db.audit(user.username, "password_changed")
    return {"ok": True, "oidc_unlinked": unlinked}


def _end_sessions(c: Context, user: User, why: str, keep: str = "") -> bool:
    """End the sessions of this account, except `keep`, and remove its SSO link (it may have been made with a stolen
    session; linking again needs the password). Both at once: otherwise an SSO login in between would stay.
    Returns whether there was a link."""
    with c.db.transaction() as tx:
        tx.execute("DELETE FROM sessions WHERE user_id=? AND token<>?", (user.id, keep))
        linked = tx.execute("UPDATE users SET oidc_sub=NULL WHERE id=? AND oidc_sub IS NOT NULL", (user.id,)).rowcount
    if linked:
        c.db.audit(user.username, "oidc_unlinked", {"reason": why})
    return bool(linked)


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
    _check_provider(c, issuer)
    meta["_at"] = time.time()
    c.state["oidc_meta"] = meta
    return meta


def _check_provider(c: Context, issuer: str) -> None:
    """A user number only means something at the provider that gave it: with another provider, the links made at the
    previous one are removed. Called when the provider has answered, so a typing error in the settings costs nothing."""
    known = c.db.get_setting("oidc_issuer")
    if known == issuer:
        return
    if known and (removed := c.db.execute("UPDATE users SET oidc_sub=NULL WHERE oidc_sub IS NOT NULL").rowcount):
        c.db.audit("system", "oidc_unlinked", {"reason": "other_provider", "accounts": removed})
    c.db.set_setting("oidc_issuer", issuer)


def _secure_url(url: str) -> bool:
    """https, or plain http to this machine only (a local identity provider for tests)."""
    u = urlparse(url)
    return u.scheme == "https" or (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1"))


def _redirect_uri(c: Context) -> str:
    # From the settings, never from the Host header (SSO is off without LAI_PUBLIC_URL).
    return c.settings.public_url.rstrip("/") + "/api/auth/oidc/callback"


def _pending_seal(c: Context, state: str, verifier: str, link: str | None) -> str:
    """The SSO login in progress lives in a sealed cookie, not in server memory: nothing to fill up or push out.
    link: the session (hash) that wants to link its account, or None to log in."""
    data = {"s": state, "v": verifier, "u": link, "t": int(time.time())}
    return seal(json.dumps(data), "oidc|" + server_key(c))


def _pending_open(c: Context, request: Request, state: str) -> dict | None:
    try:
        raw = request.cookies.get(OIDC_COOKIE) or ""
        if not raw.isascii() or not raw.startswith("enc1:"):
            return None
        data = json.loads(unseal(raw, "oidc|" + server_key(c)))
        fresh = 0 <= time.time() - data["t"] <= OIDC_MAX_AGE
        return data if fresh and state and same_text(data["s"], state) else None
    except (ValueError, TypeError, KeyError):
        return None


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
        attempt = _code_attempt(c, request, user)
        seed = _seed(c, row)
        if not seed:
            attempt.undo()
            raise HTTPException(409, "mfa_seed_unreadable")
        step = totp_counter(seed, body.code, after=row["totp_last"] or 0)
        if step is None or not _use_code(c, user, step):
            raise HTTPException(400, "invalid_code")
        attempt.undo()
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
    params = {
        "response_type": "code",
        "client_id": c.settings.oidc_client_id,
        "redirect_uri": _redirect_uri(c),
        "scope": "openid profile email",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    resp = RedirectResponse(meta["authorization_endpoint"] + "?" + urlencode(params))
    # The state is bound to this browser: a callback link started by someone else is refused.
    resp.set_cookie(
        OIDC_COOKIE,
        _pending_seal(c, state, verifier, _session_hash(request) if link_user else None),
        max_age=OIDC_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=c.settings.secure_cookies,
        path="/api/auth/oidc",
    )
    return resp


@router.get("/oidc/callback")
async def oidc_callback(request: Request, code: str = "", state: str = "", error: str = "", c: Context = Depends(ctx)):
    if error:
        return _login_error("oidc_denied")
    pend = _pending_open(c, request, state)
    if not pend or not code:
        return _login_error("oidc_state")
    try:
        meta = await _oidc_meta(c)
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _redirect_uri(c),
            "client_id": c.settings.oidc_client_id,
            "code_verifier": pend["v"],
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
    if pend["u"]:
        # Explicit link from a logged-in local account, by the session that started it and still exists. Never creates
        # accounts.
        user = optional_user(request)
        if user is None or pend["u"] != _session_hash(request):
            return _login_error("oidc_state")
        try:
            cur = c.db.execute(
                "UPDATE users SET oidc_sub=? WHERE id=(SELECT user_id FROM sessions WHERE token=?) AND oidc_sub IS NULL",
                (str(sub), pend["u"]),
            )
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
    row = c.db.one("SELECT id,username FROM users WHERE oidc_sub=?", (str(sub),))
    if row is None:
        return _login_error("oidc_not_linked")
    resp = RedirectResponse("/#/")
    # SSO counts as one factor: an account with MFA still enters its code, unless the operator chose to trust
    # the identity provider's own MFA (LAI_OIDC_TRUST_MFA=1).
    if not _new_session(c, resp, row["id"], page=True, still=("oidc_sub", str(sub)), mfa_done=c.settings.oidc_trust_mfa):
        return _login_error("oidc_not_linked")
    # A page cannot read the headers of a redirect. What comes after the # is not sent to any server.
    resp.headers["location"] += "?" + urlencode({"page": resp.headers[PAGE_HEADER]})
    resp.delete_cookie(OIDC_COOKIE, path="/api/auth/oidc")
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


# Part of the change itself, so there is always an administrator left.
_NOT_LAST_ADMIN = "(role<>'admin' OR (SELECT COUNT(*) FROM users WHERE role='admin')>1)"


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
    try:
        c.db.execute(
            "INSERT INTO users(username,pw_hash,role,created,must_change_pw) VALUES(?,?,?,?,1)",
            (username, hash_password(body.password), body.role, time.time()),
        )
    except sqlite3.IntegrityError:  # made by someone else just now
        raise HTTPException(409, "user_exists") from None
    c.db.audit(admin.username, "user_added", {"username": username, "role": body.role})
    return {"ok": True}


@users_router.delete("/{user_id}")
def delete_user(user_id: int, admin: User = Depends(require_admin), c: Context = Depends(ctx)):
    if user_id == admin.id:
        raise HTTPException(400, "cannot_delete_self")
    row = _target(c, user_id)
    if not c.db.execute(f"DELETE FROM users WHERE id=? AND {_NOT_LAST_ADMIN}", (user_id,)).rowcount:
        _target(c, user_id)  # gone already: 404
        raise HTTPException(400, "last_admin")
    c.db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))  # after the account: no new one can be made
    c.state.get("totp_pending", {}).pop(user_id, None)
    c.db.audit(admin.username, "user_deleted", {"username": row["username"]})
    return {"ok": True}


@users_router.post("/{user_id}/role")
def set_role(user_id: int, body: RoleIn, admin: User = Depends(require_admin), c: Context = Depends(ctx)):
    row = _target(c, user_id)
    if row["role"] == "admin" and body.role != "admin" and user_id == admin.id:
        raise HTTPException(400, "last_admin")
    changed = c.db.execute(
        f"UPDATE users SET role=? WHERE id=? AND (?='admin' OR {_NOT_LAST_ADMIN})", (body.role, user_id, body.role)
    )
    if not changed.rowcount:
        _target(c, user_id)
        raise HTTPException(400, "last_admin")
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
    """Also removes the SSO link: a reset is used when an account may be in the wrong hands."""
    if user_id == admin.id:
        raise HTTPException(400, "cannot_reset_self")
    row = _target(c, user_id)
    c.db.execute(
        "UPDATE users SET pw_hash=?, must_change_pw=1, oidc_sub=NULL WHERE id=?", (hash_password(body.password), user_id)
    )
    c.db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
    c.db.audit(admin.username, "user_password_reset", {"username": row["username"]})
    return {"ok": True}
