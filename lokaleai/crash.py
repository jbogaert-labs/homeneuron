"""Crash reporter: unhandled errors (server, background jobs and the browser) are kept in the database,
grouped by fingerprint, so an admin can read them, export them and report a bug on GitHub.

Nothing leaves the box by itself: the GitHub link only opens a pre-filled issue form in the admin's browser.
"""

from __future__ import annotations

import hashlib
import json
import logging
import platform
import re
import sys
import time
import traceback
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from . import __version__
from .context import Context, User, client_ip, ctx, current_user, require_admin

router = APIRouter(prefix="/api/crash", tags=["crash"])
SETTING = "crash.settings"
DEFAULTS = {"enabled": True, "client_errors": True}
# Values that should never end up in a report someone posts publicly.
_SECRET_RE = re.compile(
    r"(?i)((?:password|passwd|secret|token|api[_-]?key|authorization|cookie|session)[\"']?\s*[:=]\s*[\"']?)([^\s\"',;&]+)"
)


_IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6 = re.compile(r"\b(?:[0-9a-f]{1,4}:){2,7}[0-9a-f]{1,4}\b", re.I)
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_URL_HOST = re.compile(r"(?i)\b(https?|wss?)://[^/\s\"'<>]+")
_AUTH = re.compile(r"(?i)(\b(?:proxy-)?authorization[\"']?\s*[:=]\s*[\"']?)[^\r\n\"',]+")
# Names on private networks, and the name of this machine.
_LOCAL_HOST = re.compile(r"(?i)\b(?:[a-z0-9-]+\.)+(?:lan|local|localdomain|home|internal|intern|intranet|home\.arpa)\b")
_HOSTNAME = "" if platform.node().lower() in ("localhost", "lokale-ai", "lokaleai") else platform.node()
# Numbers and ids that differ every time: the same error should be one row with a count.
_VARIES = re.compile(r"0x[0-9a-f]+|\b(?=[a-z-]*\d)[0-9a-f][0-9a-f-]{7,}\b|\d+", re.I)
_HOME = re.compile(r"/(home|Users)/[^/\s\"']+")


def redact(text: str) -> str:
    """Remove secrets and anything that identifies the installation (addresses, host names, mail, user dirs)."""
    # Whole credentials first: "Authorization: Bearer x" would otherwise lose only the word "Bearer".
    text = re.sub(r"(?i)\b(bearer|basic)\s+[a-z0-9._~+/=-]+", r"\1 ***", text or "")
    text = _AUTH.sub(lambda m: m.group(1) + "***", text)
    text = _SECRET_RE.sub(lambda m: m.group(1) + "***", text)
    text = _URL_HOST.sub(lambda m: m.group(1) + "://<host>", text)
    text = _EMAIL.sub("<email>", text)
    text = _LOCAL_HOST.sub("<host>", text)
    if len(_HOSTNAME) > 3:
        text = re.sub(rf"(?i)\b{re.escape(_HOSTNAME)}\b", "<host>", text)
    text = _IPV4.sub("<ip>", text)
    text = _IPV6.sub("<ip>", text)
    return _HOME.sub(lambda m: f"/{m.group(1)}/<user>", text)


def settings(c: Context) -> dict:
    stored = c.db.get_setting(SETTING, {}) or {}
    return {k: bool(stored.get(k, v)) for k, v in DEFAULTS.items()}


def record(c: Context, source: str, message: str, detail: str = "") -> int | None:
    """Store (or count again) one error. Never raises: the crash reporter must not crash."""
    try:
        if not settings(c)["enabled"]:
            return None
        message = redact(str(message))[:500]
        detail = redact(detail)[-20000:]
        last_frame = next((ln.strip() for ln in reversed(detail.splitlines()) if ln.strip().startswith("File ")), "")
        what = _VARIES.sub("#", f"{source}|{message[:200]}")
        fp = hashlib.sha256(f"{what}|{last_frame}|{__version__}".encode()).hexdigest()[:24]
        now = time.time()
        c.db.execute(
            "INSERT INTO crashes(first_ts,last_ts,count,fingerprint,source,message,detail,version) VALUES(?,?,1,?,?,?,?,?) "
            "ON CONFLICT(fingerprint) DO UPDATE SET last_ts=excluded.last_ts, count=count+1, detail=excluded.detail",
            (now, now, fp, source[:80], message, detail, __version__),
        )
        c.db.trim_crashes()
        row = c.db.one("SELECT id FROM crashes WHERE fingerprint=?", (fp,))
        return row["id"] if row else None
    except Exception:  # noqa: BLE001
        return None


def record_exception(c: Context, source: str, exc: BaseException) -> int | None:
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return record(c, source, f"{type(exc).__name__}: {exc}", tb)


class CrashLogHandler(logging.Handler):
    """Errors logged by the app (and warnings with a traceback, e.g. failed background collectors)."""

    def __init__(self, c: Context):
        super().__init__(level=logging.WARNING)
        self.c = c

    def emit(self, record_: logging.LogRecord) -> None:
        if record_.levelno < logging.ERROR and not record_.exc_info:
            return
        detail = ""
        if record_.exc_info:
            detail = "".join(traceback.format_exception(*record_.exc_info))
        record(self.c, f"log:{record_.name}", record_.getMessage(), detail)


def install(app, c: Context) -> None:
    """Hook the reporter into the app: unhandled request errors and the lokaleai loggers."""

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        crash_id = record_exception(c, f"api:{request.method} {request.url.path}", exc)
        # A warning without traceback: the handler below does not store it a second time.
        logging.getLogger("lokaleai").warning("unhandled error on %s %s (crash #%s)", request.method, request.url.path, crash_id)
        headers = c.state["headers"](request.url.path) if "headers" in c.state else None
        return JSONResponse({"detail": "internal_error", "crash_id": crash_id}, status_code=500, headers=headers)

    logging.getLogger("lokaleai").addHandler(CrashLogHandler(c))


def environment() -> dict:
    return {
        "version": __version__,
        "python": sys.version.split()[0],
        "platform": platform.platform(terse=True),
        "machine": platform.machine(),
    }


def issue_url(c: Context, row: dict) -> str | None:
    repo = c.settings.issue_repo
    if not repo:
        return None
    env = environment()
    detail = redact(row.get("detail") or "").strip()  # again: rows from older versions were redacted less
    if len(detail) > 3500:  # GitHub refuses very long URLs
        detail = "…\n" + detail[-3500:]
    body = (
        f"**What happened**\n\n<!-- Describe what you did when this happened. -->\n\n"
        f"**Error**\n\n`{redact(row['message'])}`\n\nSource: `{row['source']}` · seen {row['count']}x\n\n"
        f"```\n{detail}\n```\n\n"
        f"**Environment**\n\nHomeNeuron {env['version']} · Python {env['python']} · {env['platform']} ({env['machine']})"
        f" · managed by: {c.settings.managed_by or 'self'}\n"
    )
    title = f"Crash: {redact(row['message'])[:90]}"
    return f"https://github.com/{repo}/issues/new?" + urlencode({"title": title, "body": body, "labels": "bug"})


class SettingsIn(BaseModel):
    enabled: bool
    client_errors: bool = True


class ClientError(BaseModel):
    message: str = Field(max_length=500)
    detail: str = Field(default="", max_length=4000)
    page: str = Field(default="", max_length=200)


@router.get("")
def list_crashes(_: User = Depends(require_admin), c: Context = Depends(ctx)):
    rows = [dict(r) for r in c.db.all("SELECT * FROM crashes ORDER BY last_ts DESC LIMIT 200")]
    for r in rows:
        r["issue_url"] = issue_url(c, r)
    return {"settings": settings(c), "environment": environment(), "crashes": rows, "issue_repo": c.settings.issue_repo or None}


@router.post("/settings")
def save_settings(body: SettingsIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
    c.db.set_setting(SETTING, body.model_dump())
    c.db.audit(user.username, "crash_settings", body.model_dump())
    return {"ok": True}


@router.delete("")
def clear(user: User = Depends(require_admin), c: Context = Depends(ctx)):
    c.db.execute("DELETE FROM crashes")
    c.db.audit(user.username, "crash_cleared")
    return {"ok": True}


@router.get("/export")
def export(fmt: str = "json", _: User = Depends(require_admin), c: Context = Depends(ctx)):
    rows = [dict(r) for r in c.db.all("SELECT * FROM crashes ORDER BY last_ts DESC")]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if fmt == "txt":
        env = environment()
        lines = [f"HomeNeuron crash log, exported {time.strftime('%Y-%m-%d %H:%M:%S')}", json.dumps(env), ""]
        for r in rows:
            when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["last_ts"]))
            lines += [
                f"=== #{r['id']} {when} · {r['count']}x · {r['source']} · v{r['version']}",
                r["message"],
                r["detail"] or "",
                "",
            ]
        return Response(
            "\n".join(lines),
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="lokale-ai-crashlog-{stamp}.txt"'},
        )
    data = json.dumps({"environment": environment(), "crashes": rows}, indent=2)
    return Response(
        data,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="lokale-ai-crashlog-{stamp}.json"'},
    )


@router.post("/client")
def client_error(body: ClientError, request: Request, user: User = Depends(current_user), c: Context = Depends(ctx)):
    """Errors from the browser (JavaScript). Limited per client so a broken page cannot flood the table."""
    if not settings(c)["client_errors"]:
        return {"ok": False}
    bucket = c.state.setdefault("client_errors", {})
    if len(bucket) > 5000:  # many distinct addresses: start over rather than grow without bound
        bucket.clear()
    key, now = client_ip(request), time.time()
    hits = [t for t in bucket.get(key, []) if now - t < 60]
    if len(hits) >= 20:
        raise HTTPException(429, "too_many_attempts")
    bucket[key] = hits + [now]
    record(c, f"browser:{body.page or '?'}", body.message, body.detail)
    return {"ok": True}
