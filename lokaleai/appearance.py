"""How the app looks: an accent colour, a background picture and a logo, the same for everybody.

Everything lives in the database, so it is part of the backups. The login page shows it too, so these are public.
Nothing chosen = the standard look.
"""

from __future__ import annotations

import base64
import hashlib
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from .context import Context, User, ctx, require_admin, setting_lock

router = APIRouter(tags=["appearance"])
SETTING = "appearance"
DEFAULTS = {"accent": "", "background_on": True, "background_strength": 100}
Kind = Literal["logo", "background"]
MAX_BYTES = {"logo": 512 * 1024, "background": 4 * 1024 * 1024}


class AppearanceIn(BaseModel):
    accent: str = Field("", pattern=r"^(#[0-9a-fA-F]{6})?$")
    background_on: bool = True
    background_strength: int = Field(100, ge=10, le=100)


def image_type(data: bytes) -> str | None:
    """By content, not by name. No SVG: that is a document that can hold scripts."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def public(c: Context) -> dict:
    """Settings, with the address of each picture (a new picture has a new address) or None."""
    s = c.db.get_setting(SETTING, {}) or {}
    out = {k: s.get(k, v) for k, v in DEFAULTS.items()}
    for kind in MAX_BYTES:
        out[kind] = f"/branding/{kind}?v={s[kind]}" if s.get(kind) else None
    return out


@router.put("/api/appearance")
async def save(body: AppearanceIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
    async with setting_lock(c, SETTING):
        c.db.set_setting(SETTING, {**(c.db.get_setting(SETTING, {}) or {}), **body.model_dump()})
    c.db.audit(user.username, "appearance_saved", body.model_dump())
    return public(c)


@router.post("/api/appearance/{kind}")
async def upload(kind: Kind, file: UploadFile, user: User = Depends(require_admin), c: Context = Depends(ctx)):
    data = await file.read(MAX_BYTES[kind] + 1)
    if len(data) > MAX_BYTES[kind]:
        raise HTTPException(400, "image_too_large")
    media = image_type(data)
    if not media:
        raise HTTPException(400, "bad_image")
    async with setting_lock(c, SETTING):
        c.db.set_setting(f"{SETTING}.{kind}", {"type": media, "data": base64.b64encode(data).decode()})
        s = c.db.get_setting(SETTING, {}) or {}
        c.db.set_setting(SETTING, {**s, kind: hashlib.sha256(data).hexdigest()[:16]})
    c.db.audit(user.username, "appearance_picture", {"kind": kind, "bytes": len(data)})
    return public(c)


@router.delete("/api/appearance/{kind}")
async def remove(kind: Kind, user: User = Depends(require_admin), c: Context = Depends(ctx)):
    async with setting_lock(c, SETTING):
        s = c.db.get_setting(SETTING, {}) or {}
        s.pop(kind, None)
        c.db.set_setting(SETTING, s)
        c.db.set_setting(f"{SETTING}.{kind}", None)
    c.db.audit(user.username, "appearance_picture_removed", {"kind": kind})
    return public(c)


@router.get("/branding/{kind}")
def picture(kind: Kind, c: Context = Depends(ctx)):
    pic = c.db.get_setting(f"{SETTING}.{kind}")
    if not pic:
        raise HTTPException(404, "not_found")
    headers = {"Cache-Control": "public, max-age=31536000, immutable"}  # the address changes with the picture
    return Response(base64.b64decode(pic["data"]), media_type=pic["type"], headers=headers)
