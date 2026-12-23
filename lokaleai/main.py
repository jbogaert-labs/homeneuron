"""Application factory and core routes (plugins admin, about & updates, audit)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import errno
import fcntl
import getpass
import ipaddress
import json
import logging
import os
import re
import socket
import sqlite3
import ssl
import sys
import time
from pathlib import Path

import httpx
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__, appearance, backup, crash, updates
from .auth import USERNAME_PATTERN, bootstrap_admin, ensure_setup_token, find_user, seal_seeds, users_router
from .auth import router as auth_router
from .config import OFFICIAL_REPO, Settings
from .context import Context, User, ctx, current_user, require_admin, setting_lock
from .db import DB, DatabaseTooNew, is_disk_full
from .plugins import PLUGIN_ID, PluginRegistry, fits, install_zip
from .plugins.usage import build_proxy
from .security import Busy
from .web import SERVER, UPLOADS, LocalNames, Protocol, RequestLimits

log = logging.getLogger("lokaleai")
STATIC = Path(__file__).parent / "static"
MAX_PLUGIN_ZIP = 25 * 1024 * 1024
# Put here by the installer, which makes a backup of the database before every update.
INSTALLED = Path(sys.prefix).is_relative_to("/opt/lokale-ai")


# Written by the installer when this machine refuses part of the systemd sandbox (shown under Admin > About).
SANDBOX_DROPIN = Path("/etc/systemd/system/lokale-ai.service.d/10-container.conf")


class PageGZip(GZipMiddleware):
    """Compress everything but the page itself: a reverse proxy that adds a stylesheet to the HTML
    (nginx sub_filter) can only do that in plain text. The page is about 1 kB, so this costs nothing."""

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope["path"] in ("/", "/index.html"):
            await self.app(scope, receive, send)
        else:
            await super().__call__(scope, receive, send)


class SideServer(uvicorn.Server):
    """An extra listener inside the app: the main server handles the signals and stops this one."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def _listen(host: str, port: int) -> socket.socket:
    host = host.strip("[]") or "0.0.0.0"
    return socket.create_server((host, port), family=socket.AF_INET6 if ":" in host else socket.AF_INET)


def _proxy_server(c: Context) -> tuple[SideServer, socket.socket] | None:
    """The metering proxy. A port that is in use switches off only the proxy; the Usage page says so."""
    s = c.settings
    try:
        sock = _listen(s.proxy_host, s.proxy_port)
    except (OSError, OverflowError) as exc:
        log.error("the metering proxy is off, port %s cannot be used: %s", s.proxy_port, exc)
        c.state["proxy_error"] = "port_in_use" if getattr(exc, "errno", None) == errno.EADDRINUSE else "cannot_listen"
        return None
    app = build_proxy(c, c.plugins.plugins["usage"])
    if s.proxy_host in ("127.0.0.1", "::1", "localhost") and not s.proxy_key:
        app = LocalNames(app, s.public_url)
    return SideServer(uvicorn.Config(app, http=Protocol, server_header=False, log_level="warning")), sock


def _tls_server(app: FastAPI, s: Settings) -> tuple[SideServer, socket.socket] | None:
    """The direct HTTPS listener. A problem with it (certificate, port in use) never stops the app itself."""
    # The peer address is used as it is: this listener is for direct visits, not for a reverse proxy.
    cfg = uvicorn.Config(
        app, port=s.tls_port, ssl_certfile=s.tls_cert, ssl_keyfile=s.tls_key,
        lifespan="off", proxy_headers=False, log_config=None, http=Protocol, server_header=False,
    )  # fmt: skip
    try:
        cfg.load()
        sock = _listen(s.host, s.tls_port)
    except (OSError, OverflowError, ssl.SSLError) as exc:
        log.warning("direct HTTPS on port %s is off: %s", s.tls_port, exc)
        return None
    return SideServer(cfg), sock


class EnableIn(BaseModel):
    enabled: bool


def create_app(settings: Settings | None = None, start_background: bool = True) -> FastAPI:
    settings = settings or Settings()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        c: Context = app.state.ctx
        proxy_server = tls = None
        if start_background:
            c.plugins.start()
            c.state["prune"] = asyncio.create_task(_prune_loop(c))
            if settings.proxy_enabled and (made := _proxy_server(c)):
                proxy_server, sock = made
                c.state["proxy"] = asyncio.create_task(proxy_server.serve(sockets=[sock]))
            if settings.tls_port and (made := _tls_server(app, settings)):
                tls, sock = made
                c.state["tls"] = asyncio.create_task(tls.serve(sockets=[sock]))
                c.state["tls_port"] = settings.tls_port
        yield
        for server in (proxy_server, tls):
            if server:
                server.should_exit = True
        await c.plugins.stop()
        if "prune" in c.state:
            c.state["prune"].cancel()
        for task in ("proxy", "tls"):
            if task in c.state:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(c.state[task], 5)
        await c.http.aclose()
        with contextlib.suppress(sqlite3.Error):
            c.db.close()

    app = FastAPI(title="HomeNeuron", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    c = Context(settings=settings, db=DB(settings.db_path, owner=True, copy_first=not INSTALLED), http=httpx.AsyncClient())
    c.plugins = PluginRegistry(c)
    app.state.ctx = c
    bootstrap_admin(c)
    seal_seeds(c)
    ensure_setup_token(c)
    crash.install(app, c)

    @app.exception_handler(Busy)
    async def busy(request: Request, exc: Busy):
        return JSONResponse({"detail": "busy"}, status_code=503, headers={"Retry-After": "3"})

    @app.exception_handler(sqlite3.Error)
    @app.exception_handler(OSError)
    async def storage_error(request: Request, exc: Exception):
        if is_disk_full(exc) or c.db.disk_full:
            log.warning("disk full: %s %s refused", request.method, request.url.path)
            return JSONResponse({"detail": "disk_full"}, status_code=507)
        raise exc

    @app.exception_handler(UnicodeEncodeError)
    async def bad_text(request: Request, exc: UnicodeEncodeError):
        # Half of a surrogate pair ("\ud800") is valid JSON but not text that can be stored or hashed.
        if exc.reason == "surrogates not allowed":
            return JSONResponse({"detail": "invalid_input"}, status_code=422)
        raise exc

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        # What is wrong and where, without repeating what was sent.
        errors = [{k: e[k] for k in ("type", "loc", "msg")} for e in exc.errors()]
        half = any(e["type"] == "string_unicode" for e in errors)  # half of a surrogate pair, see bad_text
        return JSONResponse({"detail": "invalid_input" if half else errors}, status_code=422)

    @app.exception_handler(OverflowError)
    async def too_big(request: Request, exc: OverflowError):
        if "SQLite" in str(exc):  # a number that no row can have
            return JSONResponse({"detail": "invalid_input"}, status_code=422)
        raise exc

    CSP = (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; "
        "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )
    PERMISSIONS_POLICY = (
        "accelerometer=(), camera=(), geolocation=(), gyroscope=(), magnetometer=(), microphone=(), "
        "payment=(), usb=(), interest-cohort=()"
    )

    def headers(path: str) -> dict[str, str]:
        out = {
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "same-origin",
            "Permissions-Policy": PERMISSIONS_POLICY,
            "Cross-Origin-Opener-Policy": "same-origin",
            "Cross-Origin-Resource-Policy": "same-origin",
            "Content-Security-Policy": CSP,
            # Static files: always revalidate (cheap 304 via ETag), so a browser never keeps old JS after an update.
            "Cache-Control": "no-store" if path.startswith("/api/") else "no-cache",
        }
        if c.settings.hsts:
            # Off by default: a reverse proxy (NPM) usually sets HSTS, and a duplicate header fails scanners.
            out["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        return out

    c.state["headers"] = headers  # also for the answers that are made outside the middleware (crash.py)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # CSRF: state-changing API calls must carry our custom header (not settable cross-site without CORS).
        if (
            request.method not in {"GET", "HEAD", "OPTIONS"}
            and request.url.path.startswith("/api/")
            and request.headers.get("x-lai") != "1"
        ):
            return JSONResponse({"detail": "csrf"}, status_code=403)
        if request.method == "POST" and request.url.path.startswith(tuple(p for p, _ in UPLOADS)):
            try:  # before the file is taken in; the route itself checks it again
                await asyncio.to_thread(require_admin, request)
            except HTTPException as exc:
                return JSONResponse({"detail": exc.detail}, exc.status_code, headers={"Connection": "close"})
        resp: Response = await call_next(request)
        for name, value in headers(request.url.path).items():
            resp.headers.setdefault(name, value)
        return resp

    # Text files and JSON travel at about a third of their size (first visit 128 -> 37 kB).
    app.add_middleware(PageGZip, minimum_size=1000)
    app.add_middleware(RequestLimits, headers=headers)

    app.include_router(auth_router)
    app.include_router(users_router)
    app.include_router(updates.router)
    app.include_router(crash.router)
    app.include_router(appearance.router)
    c.plugins.mount(app)

    # ------------------------------------------------------------ plugins --
    @app.get("/api/plugins")
    def plugins(user: User = Depends(current_user), c: Context = Depends(ctx)):
        enabled = c.plugins.enabled_map()
        out = []
        for p in sorted(c.plugins.plugins.values(), key=lambda p: p.order):
            if not enabled[p.id] and not user.is_admin:
                continue
            m = p.manifest(enabled[p.id])
            if user.is_admin:
                m["config"] = p.config(c)
            out.append(m)
        return {
            "plugins": out,
            "external_allowed": c.settings.allow_external_plugins,
            "container": c.settings.managed_by == "docker",
        }

    @app.post("/api/plugins/{pid}/enabled")
    def set_enabled(pid: str, body: EnableIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
        if pid not in c.plugins.plugins:
            raise HTTPException(404, "unknown_plugin")
        c.plugins.set_enabled(pid, body.enabled)
        c.db.audit(user.username, "plugin_enabled" if body.enabled else "plugin_disabled", {"id": pid})
        return {"ok": True}

    @app.post("/api/plugins/{pid}/config")
    async def set_config(pid: str, request: Request, user: User = Depends(require_admin), c: Context = Depends(ctx)):
        p = c.plugins.plugins.get(pid)
        if p is None:
            raise HTTPException(404, "unknown_plugin")
        try:
            body = await request.json()
        except (ValueError, RecursionError):
            raise HTTPException(400, "bad_config") from None
        if not isinstance(body, dict):
            raise HTTPException(400, "bad_config")
        clean = {}
        for f in p.settings_schema:
            if f["key"] not in body:
                continue
            v = body[f["key"]]
            t = f.get("type")
            if not fits(f, v) or (t == "json" and len(json.dumps(v)) > 100_000):
                raise HTTPException(400, f"bad_value:{f['key']}")
            if t == "bool":
                if isinstance(v, str) and v.strip().lower() in {"false", "0", "no", "off", ""}:
                    v = False
                elif not isinstance(v, bool):
                    v = bool(v)
            if t in {"text", "textarea"}:
                v = str(v)[:10000]
            clean[f["key"]] = v
        async with setting_lock(c, f"plugin.{pid}"):
            stored = c.db.get_setting(f"plugin.{pid}", {}) or {}
            stored.update(clean)
            c.db.set_setting(f"plugin.{pid}", stored)
        c.db.audit(user.username, "plugin_config", {"id": pid, "keys": sorted(clean)})
        return {"ok": True}

    @app.post("/api/plugins/install")
    async def install(file: UploadFile, user: User = Depends(require_admin), c: Context = Depends(ctx)):
        data = await file.read(MAX_PLUGIN_ZIP + 1)
        if len(data) > MAX_PLUGIN_ZIP:
            raise HTTPException(400, "zip_too_large")
        import hashlib

        pid = install_zip(c, data)
        c.db.audit(user.username, "plugin_installed", {"id": pid, "sha256": hashlib.sha256(data).hexdigest()})
        return {"ok": True, "id": pid, "restart_required": True}

    @app.get("/api/plugins/{pid}/ui.js")
    def external_ui(pid: str, _: User = Depends(current_user), c: Context = Depends(ctx)):
        p = c.plugins.plugins.get(pid)
        if not PLUGIN_ID.match(pid) or p is None or p.builtin or not p.ui_path or not p.ui_path.exists():
            raise HTTPException(404, "not_found")
        return FileResponse(p.ui_path, media_type="text/javascript")

    @app.post("/api/restart")
    async def restart(user: User = Depends(require_admin), c: Context = Depends(ctx)):
        c.db.audit(user.username, "restart")
        asyncio.get_running_loop().call_later(0.5, os._exit, 3)  # service manager restarts us
        return {"ok": True}

    # --------------------------------------------------- about & updates --
    @app.get("/api/about")
    async def about(_: User = Depends(current_user), c: Context = Depends(ctx)):
        info = await updates.overview(c)
        return {
            "version": __version__,
            "uptime_s": round(time.time() - c.started),
            "sandbox_relaxed": SANDBOX_DROPIN.exists(),
            "managed_by": info["managed_by"],
            "update_repo": info["update_repo"],
            "latest": info["latest"],
            "update_available": info["update_available"],
            "check_failed": info["check_failed"],
            "update_pending": info["pending"],
            "sponsor_url": info["sponsor_url"],
            "bmc_url": info["bmc_url"],
        }

    @app.get("/api/audit")
    def audit(limit: int = 200, _: User = Depends(require_admin), c: Context = Depends(ctx)):
        rows = c.db.all("SELECT ts,username,action,detail FROM audit ORDER BY id DESC LIMIT ?", (max(1, min(limit, 1000)),))
        return [dict(r) for r in rows]

    # The API description is only for signed-in users (a public app should not hand out its full route map).
    @app.get("/api/openapi.json", include_in_schema=False)
    def openapi(_: User = Depends(current_user)):
        return app.openapi()

    # RFC 9116: how to report a vulnerability. Expires is always a year ahead, so it never goes stale.
    @app.get("/.well-known/security.txt", include_in_schema=False)
    def security_txt(c: Context = Depends(ctx)):
        repo = c.settings.issue_repo or OFFICIAL_REPO
        expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 365 * 86400))
        body = (
            f"Contact: https://github.com/{repo}/security/advisories/new\n"
            f"Policy: https://github.com/{repo}/blob/main/SECURITY.md\n"
            f"Expires: {expires}\n"
            "Preferred-Languages: en, nl\n"
        )
        return Response(body, media_type="text/plain; charset=utf-8")

    # async and without dependencies: it must answer while every worker thread is busy.
    @app.head("/healthz", include_in_schema=False)
    @app.get("/healthz")
    async def healthz():
        try:
            healthy = c.db.healthy()
        except Exception:  # noqa: BLE001
            healthy = False
        if not healthy:
            return JSONResponse({"ok": False, "version": __version__, "db": False}, status_code=503)
        if c.db.disk_full:
            return JSONResponse({"ok": False, "version": __version__, "db": True, "disk": "full"}, status_code=503)
        return {"ok": True, "version": __version__, "db": True, "disk": "ok"}

    @app.get("/api/{path:path}", include_in_schema=False)
    def no_such_api(path: str):
        raise HTTPException(404, "not_found")  # in JSON; other addresses get 404.html

    app.mount("/", StaticFiles(directory=STATIC, html=True), name="static")
    return app


async def _prune_loop(c: Context) -> None:
    while True:
        try:
            await asyncio.to_thread(c.db.prune, c.settings.retention_days, c.settings.audit_days)
        except Exception:  # noqa: BLE001
            log.warning("prune failed", exc_info=True)
        await asyncio.sleep(3600)


def _create_user(db: DB, name: str, password: str) -> bool:
    try:
        db.execute("INSERT INTO users(username,pw_hash,role,created) VALUES(?,?,?,?)", (name, password, "admin", time.time()))
    except sqlite3.IntegrityError:
        return False
    return True


def env_value(text: str) -> str:
    """A value from the settings file as systemd reads it: without the quotes around it."""
    text = text.strip()
    return text[1:-1] if len(text) > 1 and text[0] == text[-1] and text[0] in "\"'" else text


def admin_cli(argv: list[str]) -> int:
    """Recovery without the web UI (e.g. a lost MFA phone): run as root or the service user on the box.

    lokale-ai admin list | reset-mfa USER | reset-password USER | create-admin USER
    """
    from .security import hash_password

    ap = argparse.ArgumentParser(prog="lokale-ai admin", description="HomeNeuron account recovery")
    ap.add_argument("action", choices=["list", "reset-mfa", "reset-password", "create-admin"])
    ap.add_argument("user", nargs="?")
    a = ap.parse_args(argv)
    # On an installed box the settings live in /etc/lokale-ai.env (readable for the lokaleai group).
    env_file = backup.env_file()
    if "LAI_DATA_DIR" not in os.environ and env_file.is_file():
        try:
            for line in env_file.read_text().splitlines():
                if line.startswith("LAI_DATA_DIR="):
                    os.environ["LAI_DATA_DIR"] = env_value(line.split("=", 1)[1])
        except OSError as exc:
            print(f"Cannot read {env_file}: {exc.strerror}. Run this as root or as the service user.", file=sys.stderr)
            return 1
    path = Settings().db_path
    if not path.is_file():  # never make an empty one here: the command would then seem to work
        print(f"No database at {path}. Set LAI_DATA_DIR to the data directory of the app.", file=sys.stderr)
        return 1
    try:
        db = DB(path)
    except DatabaseTooNew as exc:
        print(exc, file=sys.stderr)
        return 1
    if a.action == "list":
        for r in db.all("SELECT username,role,totp_enabled FROM users ORDER BY id"):
            print(f"{r['username']}\t{r['role']}\tMFA {'on' if r['totp_enabled'] else 'off'}")
        return 0
    if not a.user:
        ap.error("USER is required")
    row = find_user(db, a.user)
    if a.action in {"reset-password", "create-admin"}:
        if a.action == "create-admin" and row:
            print("User exists; use reset-password.", file=sys.stderr)
            return 1
        if a.action == "create-admin" and not re.match(USERNAME_PATTERN, a.user):
            print("Not a valid user name (1-64 characters, no spaces or quotes).", file=sys.stderr)
            return 1
        if a.action == "reset-password" and not row:
            print("Unknown user.", file=sys.stderr)
            return 1
        pw = getpass.getpass("New password (min. 10): ")
        if len(pw) < 10 or pw != getpass.getpass("Again: "):
            print("Passwords too short or not the same.", file=sys.stderr)
            return 1
        if a.action == "create-admin":
            if not _create_user(db, a.user, hash_password(pw)):  # made in the meantime
                print("User exists; use reset-password.", file=sys.stderr)
                return 1
        else:
            # Like a reset by an admin: an SSO link made by someone else must not survive it.
            db.execute("UPDATE users SET pw_hash=?, must_change_pw=0, oidc_sub=NULL WHERE id=?", (hash_password(pw), row["id"]))
            db.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))
    else:  # reset-mfa
        if not row:
            print("Unknown user.", file=sys.stderr)
            return 1
        db.execute("UPDATE users SET totp_secret=NULL, totp_enabled=0, totp_last=0 WHERE id=?", (row["id"],))
        db.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))
    db.audit("cli", f"cli_{a.action.replace('-', '_')}", {"username": row["username"] if row else a.user})
    print("Done.")
    return 0


def trusted_proxies(value: str) -> list[str]:
    """LAI_FORWARDED_ALLOW_IPS as a list. "*" and very wide networks are left out: they let any client choose its
    own address with X-Forwarded-For, and the login limits and the audit log would believe it."""
    out = []
    for item in (x.strip() for x in value.split(",")):
        if not item:
            continue
        try:
            net = ipaddress.ip_network(item, strict=False)
            wide = net.prefixlen < (8 if net.version == 4 else 16)
        except ValueError:
            net, wide = None, True
        if wide:
            log.warning("LAI_FORWARDED_ALLOW_IPS: %s is ignored, list the reverse proxy's own address(es)", item)
        else:
            out.append(item)
    return out or ["127.0.0.1"]


class NoQuery(logging.Filter):
    """Access log without query strings (they can hold SSO codes)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) == 5:
            a = record.args
            record.args = (a[0], a[1], str(a[2]).split("?", 1)[0], a[3], a[4])
        return True


def hold_data_dir(path: Path, wait: float = 10):
    """Keep a lock on the data directory for as long as this process runs. Two apps on one database would both count
    every request. Waits a little for a version that is just stopping. None when another one keeps running."""
    path.mkdir(parents=True, exist_ok=True)
    lock = (path / "lokaleai.lock").open("a")
    end = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock
        except BlockingIOError:
            if time.monotonic() >= end:
                lock.close()
                return None
            time.sleep(0.25)
        except OSError as exc:  # a file system without locks
            log.warning("the data directory cannot be locked: %s", exc)
            return lock


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "admin":
        sys.exit(admin_cli(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "backup":
        sys.exit(backup.cli(sys.argv[2:]))
    ap = argparse.ArgumentParser(
        prog="lokale-ai",
        description="HomeNeuron web server. Settings come from LAI_* environment variables (see docs/install.md).",
        epilog="Account recovery: lokale-ai admin --help. Backup: lokale-ai backup --help",
    )
    ap.add_argument("--version", action="version", version=f"HomeNeuron {__version__}")
    ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    s = Settings()
    logging.getLogger("uvicorn.access").addFilter(NoQuery())
    allow = trusted_proxies(s.forwarded_allow_ips)
    if s.oidc_issuer and s.oidc_client_id and not s.public_url:
        log.warning("SSO is off: set LAI_PUBLIC_URL to the address users open, it is needed for the SSO callback")
    if s.proxy_enabled and not s.proxy_key and s.proxy_host not in ("127.0.0.1", "::1", "localhost"):
        log.warning("the metering proxy is open to the network without a key: set LAI_PROXY_KEY")
    if s.public_url and allow == ["127.0.0.1"]:
        log.warning(
            "LAI_PUBLIC_URL is set but LAI_FORWARDED_ALLOW_IPS is not: behind a reverse proxy on another host every "
            "user shares the proxy's address for the login limits. Set LAI_FORWARDED_ALLOW_IPS to the proxy's address."
        )
    lock = hold_data_dir(s.data_dir)
    if lock is None:
        sys.exit(f"HomeNeuron already runs with the data in {s.data_dir}. Stop that one first.")
    try:
        app = create_app(s)
    except DatabaseTooNew as exc:
        sys.exit(str(exc))
    uvicorn.run(app, host=s.host, port=s.port, proxy_headers=True, forwarded_allow_ips=allow, **SERVER)


if __name__ == "__main__":
    main()
