"""Self-update (Admin > Updates): current and newest version, release notes, a live update log.

The web app only asks for an update (a trigger file). `lokale-ai-update.path` starts `deploy/update.sh` as
root, which writes its output to <data>/update.log and its state to <data>/update.status. Installs managed
by ClusterForge or running in a container never update themselves.
"""

from __future__ import annotations

import json
import re
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from . import __version__
from .context import Context, User, ctx, current_user, require_admin

router = APIRouter(prefix="/api/updates", tags=["updates"])
SEMVER = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)")
CACHE_S = 3600


def semver(v: str) -> tuple[int, int, int] | None:
    m = SEMVER.match(v or "")
    return tuple(int(x) for x in m.groups()) if m else None  # type: ignore[return-value]


async def releases(c: Context, force: bool = False) -> list[dict]:
    """Published (non-draft, non-prerelease) releases with a version tag, newest first. Cached 1 h."""
    repo = c.settings.update_repo
    if not repo:
        return []
    cached = c.state.get("releases")
    if cached and not force and time.time() - cached[1] < CACHE_S:
        return cached[0]
    out: list[dict] = []
    try:
        r = await c.http.get(
            f"https://api.github.com/repos/{repo}/releases?per_page=20",
            headers={"Accept": "application/vnd.github+json"},
            timeout=8,
        )
        if r.status_code == 200 and isinstance(r.json(), list):
            for rel in r.json():
                if rel.get("draft") or rel.get("prerelease") or not semver(rel.get("tag_name", "")):
                    continue
                out.append(
                    {
                        "tag": rel["tag_name"],
                        "name": rel.get("name") or rel["tag_name"],
                        "published_at": rel.get("published_at"),
                        "url": rel.get("html_url"),
                        "notes": (rel.get("body") or "")[:20000],
                    }
                )
            out.sort(key=lambda x: semver(x["tag"]) or (0, 0, 0), reverse=True)
    except Exception:  # noqa: BLE001
        out = cached[0] if cached else []
    c.state["releases"] = (out, time.time())
    return out


def read_status(c: Context) -> dict:
    try:
        return json.loads(c.settings.update_status.read_text())
    except (OSError, ValueError):
        return {}


def can_self_update(c: Context) -> str | None:
    """None when the button may be used, else the reason code."""
    s = c.settings
    if s.managed_by == "clusterforge":
        return "managed_by_clusterforge"
    if s.managed_by == "docker":
        return "managed_by_docker"
    if not s.update_repo:
        return "no_update_repo"
    return None


async def overview(c: Context, force: bool = False) -> dict:
    s = c.settings
    rels = await releases(c, force)
    latest = rels[0]["tag"] if rels else None
    cur = semver(__version__)
    newer = [r for r in rels if (semver(r["tag"]) or (0, 0, 0)) > (cur or (0, 0, 0))]
    current = next((r for r in rels if semver(r["tag"]) == cur), None)
    status = read_status(c)
    return {
        "version": __version__,
        "latest": latest,
        "update_available": bool(newer),
        "newer": newer,
        "current_release": current,
        "managed_by": s.managed_by or None,
        "update_repo": s.update_repo or None,
        "blocked": can_self_update(c),
        "pending": s.update_trigger.exists(),
        "status": status,
        "sponsor_url": s.sponsor_url or None,
        "bmc_url": s.bmc_url or None,
        "checked_at": (c.state.get("releases") or (None, None))[1],
    }


@router.get("")
async def get_updates(refresh: int = 0, user: User = Depends(current_user), c: Context = Depends(ctx)):
    # A forced check spends the GitHub API quota: admins only, at most once a minute.
    force = bool(refresh) and user.is_admin and time.time() - c.state.get("updates_forced_at", 0) > 60
    if force:
        c.state["updates_forced_at"] = time.time()
    return await overview(c, force)


class StartIn(BaseModel):
    confirm: bool = False


@router.post("/start")
async def start(body: StartIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
    reason = can_self_update(c)
    if reason:
        raise HTTPException(409, reason)
    if not body.confirm:
        raise HTTPException(400, "confirm_mismatch")
    if read_status(c).get("state") == "running":
        raise HTTPException(409, "busy")
    info = await overview(c, force=True)
    if not info["update_available"]:
        raise HTTPException(409, "up_to_date")
    s = c.settings
    s.update_trigger.write_text(f"{time.time()} {user.username} {info['latest']}\n")
    c.db.audit(user.username, "update_requested", {"from": __version__, "to": info["latest"]})
    return {"ok": True}


@router.get("/log")
def log(offset: int = 0, _: User = Depends(require_admin), c: Context = Depends(ctx)):
    """New lines of the update log from `offset` (bytes). A smaller file than offset means a new run."""
    f = c.settings.update_log
    try:
        size = f.stat().st_size
        if offset < 0 or offset > size:
            offset = 0
        with f.open("rb") as fh:
            fh.seek(max(offset, size - 200_000) if offset == 0 else offset)
            start_at = fh.tell()
            chunk = fh.read(200_000)
        text, new_offset = chunk.decode(errors="replace"), start_at + len(chunk)
    except OSError:
        text, new_offset = "", 0
    return {"text": text, "offset": new_offset, "status": read_status(c), "pending": c.settings.update_trigger.exists()}
