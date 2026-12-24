"""Shared application context and request dependencies."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import TYPE_CHECKING, Annotated, Any

import httpx
from fastapi import HTTPException, Query, Request

from .config import Settings
from .db import DB
from .security import same_text, token_hash

if TYPE_CHECKING:
    from .plugins import PluginRegistry

SESSION_COOKIE = "lai_session"
# Over HTTPS the cookie gets the __Host- prefix: Secure, Path=/ and no Domain are then enforced by the browser.
SECURE_SESSION_COOKIE = "__Host-lai_session"


# The other half of a login. A browser sends the cookies of an address to every port on it, so to every app on this
# machine; what a page stores itself is only for that page. A page that sends this header gets a key together with a new
# session, and the cookie of that session (it starts with PAGE_SESSION) only counts together with that key. Without the
# header (a script, a page that was opened before an update) the cookie is enough.
PAGE_HEADER = "X-LAI-Page"
PAGE_SESSION = "page."
# Addresses that a browser opens by itself, without that header: the way to an SSO provider and back (guarded by a
# one-time ticket and a sealed cookie) and the code of a plugin's page (which holds no data).
COOKIE_ONLY = re.compile(r"/api/auth/oidc/(start|callback)|/api/plugins/[^/]+/ui\.js")
_KEY_LOCK = threading.Lock()


def session_cookie_name(settings) -> str:
    return SECURE_SESSION_COOKIE if settings.secure_cookies else SESSION_COOKIE


def session_cookie(request: Request) -> str | None:
    return request.cookies.get(session_cookie_name(ctx(request).settings))


@dataclass
class User:
    id: int
    username: str
    role: str
    totp_enabled: bool
    oidc_linked: bool
    mfa_ok: bool
    must_change_pw: bool = False

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def public(self) -> dict[str, Any]:
        return {
            "username": self.username,
            "role": self.role,
            "totp_enabled": self.totp_enabled,
            "oidc_linked": self.oidc_linked,
            "must_change_pw": self.must_change_pw,
        }


@dataclass
class Context:
    settings: Settings
    db: DB
    http: httpx.AsyncClient
    plugins: PluginRegistry | None = None
    started: float = field(default_factory=time.time)
    state: dict[str, Any] = field(default_factory=dict)


def web_client(**options) -> httpx.AsyncClient:
    """For requests to other services. It keeps no cookies: everyone shares it, and a cookie that a service gives to one
    user or client is not for the next one."""
    return httpx.AsyncClient(cookies=CookieJar(DefaultCookiePolicy(allowed_domains=[])), **options)


def ctx(request: Request) -> Context:
    return request.app.state.ctx


def server_key(c: Context) -> str:
    """Key for signed cookies and page keys: random, per installation, kept in the database."""
    if key := c.db.get_setting("cookie_key"):
        return key
    with _KEY_LOCK:  # the first two visitors at once
        key = c.db.get_setting("cookie_key")
        if not key:
            key = secrets.token_urlsafe(32)
            c.db.set_setting("cookie_key", key)
        return key


def page_key(c: Context, token: str) -> str:
    return hmac.new(server_key(c).encode(), f"page|{token}".encode(), hashlib.sha256).hexdigest()


def setting_lock(c: Context, key: str) -> asyncio.Lock:
    """One lock per stored setting, so a background job and an admin edit never overwrite each other."""
    locks = c.state.setdefault("setting_locks", {})
    if key not in locks:
        locks[key] = asyncio.Lock()
    return locks[key]


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _load_user(c: Context, token: str | None) -> User | None:
    if not token:
        return None
    row = c.db.one(
        "SELECT u.id,u.username,u.role,u.totp_enabled,u.oidc_sub,u.must_change_pw,s.mfa_ok,s.expires FROM sessions s "
        "JOIN users u ON u.id=s.user_id WHERE s.token=?",
        (token_hash(token),),
    )
    if row is None or row["expires"] < time.time():
        return None
    return User(
        id=row["id"],
        username=row["username"],
        role=row["role"],
        totp_enabled=bool(row["totp_enabled"]),
        oidc_linked=bool(row["oidc_sub"]),
        mfa_ok=bool(row["mfa_ok"]),
        must_change_pw=bool(row["must_change_pw"]),
    )


def optional_user(request: Request) -> User | None:
    c, token = ctx(request), session_cookie(request)
    user = _load_user(c, token)
    if user is None or not token.startswith(PAGE_SESSION) or COOKIE_ONLY.fullmatch(request.scope["path"]):
        return user
    return user if same_text(request.headers.get(PAGE_HEADER, ""), page_key(c, token)) else None


PW_CHANGE_PATHS = {"/api/auth/password", "/api/auth/logout", "/api/auth/logout-all"}


def current_user(request: Request) -> User:
    user = optional_user(request)
    if user is None:
        raise HTTPException(401, "login_required")
    if user.totp_enabled and not user.mfa_ok:
        raise HTTPException(401, "mfa_required")
    # A password set by the installer or by another admin must be replaced before anything else.
    # This looks at the path itself, whatever the Host header says.
    if user.must_change_pw and request.scope["path"] not in PW_CHANGE_PATHS:
        raise HTTPException(403, "password_change_required")
    return user


def require_admin(request: Request) -> User:
    user = current_user(request)
    if not user.is_admin:
        raise HTTPException(403, "admin_required")
    if not user.totp_enabled:
        # Admin actions need MFA set up first (local login + MFA principle).
        raise HTTPException(403, "mfa_setup_required")
    return user


# Time span for history/usage endpoints: positive and at most ~13 months (also rejects nan/inf).
Hours = Annotated[float, Query(gt=0, le=24 * 400)]
