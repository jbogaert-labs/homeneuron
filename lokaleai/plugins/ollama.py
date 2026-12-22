"""Ollama plugin: what runs right now, and load/unload on demand.

Unloading never happens implicitly: the caller must repeat the model name as
confirmation, it needs an admin with MFA, and it is written to the audit log.
"""

from __future__ import annotations

import asyncio
import time

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..context import Context, Hours, User, ctx, current_user, require_admin
from . import Plugin


async def ollama_get(c: Context, path: str) -> dict:
    r = await c.http.get(c.settings.ollama_url.rstrip("/") + path, timeout=10)
    r.raise_for_status()
    return r.json()


async def ollama_post(c: Context, path: str, body: dict, timeout: float) -> httpx.Response:
    try:
        return await c.http.post(c.settings.ollama_url.rstrip("/") + path, json=body, timeout=timeout)
    except httpx.HTTPError as exc:
        raise HTTPException(502, "ollama_error:" + type(exc).__name__) from exc


def last_clients(c: Context, model: str, since_s: int = 7 * 86400) -> list[str]:
    rows = c.db.all(
        "SELECT client, MAX(ts) AS last FROM requests WHERE model=? AND ts>? GROUP BY client ORDER BY last DESC",
        (model, time.time() - since_s),
    )
    return [r["client"] for r in rows]


class LoadIn(BaseModel):
    model: str = Field(min_length=1, max_length=200)
    # "-1" = keep loaded until Ollama restarts; otherwise a duration with a unit (Ollama refuses "30").
    keep_alive: str = Field(default="30m", pattern=r"^(-1|\d+[smh])$")


class UnloadIn(BaseModel):
    model: str = Field(min_length=1, max_length=200)
    confirm: str = Field(max_length=200)


class OllamaPlugin(Plugin):
    id = "ollama"
    version = "0.1.0"
    order = 10
    interval = 15
    name = {"en": "Running models", "nl": "Actieve modellen"}
    description = {
        "en": "What Ollama has in memory, who used it, load and unload on demand.",
        "nl": "Wat Ollama in het geheugen heeft, wie het gebruikte, laden en ontladen op vraag.",
    }
    i18n = {
        "en": {
            "loaded": "Loaded models",
            "none_loaded": "No models loaded",
            "vram": "VRAM",
            "until": "Stays until",
            "used_by": "Recently used by",
            "load": "Load",
            "unload": "Unload",
            "unload_confirm": "Type the model name to unload it. Other apps may be using it.",
            "keep_alive": "Keep loaded for",
            "version": "Ollama version",
            "unreachable": "Ollama is not reachable",
            "history": "Loaded models over time (VRAM, GB)",
            "forever": "until Ollama restarts",
            "no_models": "No models downloaded yet.",
        },
        "nl": {
            "loaded": "Geladen modellen",
            "none_loaded": "Geen modellen geladen",
            "vram": "VRAM",
            "until": "Blijft tot",
            "used_by": "Recent gebruikt door",
            "load": "Laden",
            "unload": "Ontladen",
            "unload_confirm": "Typ de modelnaam om te ontladen. Andere apps kunnen hem gebruiken.",
            "keep_alive": "Geladen houden voor",
            "version": "Ollama-versie",
            "unreachable": "Ollama is niet bereikbaar",
            "history": "Geladen modellen in de tijd (VRAM, GB)",
            "forever": "tot Ollama herstart",
            "no_models": "Nog geen modellen gedownload.",
        },
    }

    async def collect(self, c: Context) -> None:
        try:
            ps = await ollama_get(c, "/api/ps")
            up = 1.0
        except Exception:  # noqa: BLE001
            ps, up = {"models": []}, 0.0
        rows = [("ollama.up", up)]
        for m in ps.get("models", []):
            rows.append((f"ollama.vram.{m.get('name')}", round(m.get("size_vram", 0) / 1e9, 3)))
        await asyncio.to_thread(c.db.add_samples, rows)

    def router(self) -> APIRouter:
        r = APIRouter(tags=["ollama"])

        @r.get("/status")
        async def status(_: User = Depends(current_user), c: Context = Depends(ctx)):
            try:
                version = (await ollama_get(c, "/api/version")).get("version")
                ps = await ollama_get(c, "/api/ps")
            except Exception as exc:  # noqa: BLE001
                return {"reachable": False, "error": type(exc).__name__, "models": []}
            loaded = ps.get("models", [])
            used_by = await asyncio.to_thread(lambda: [last_clients(c, m.get("name", "")) for m in loaded])
            models = []
            for m, users in zip(loaded, used_by, strict=True):
                models.append(
                    {
                        "name": m.get("name"),
                        "size": m.get("size"),
                        "size_vram": m.get("size_vram"),
                        "expires_at": m.get("expires_at"),
                        "details": m.get("details", {}),
                        "context_length": m.get("context_length"),
                        "used_by": users,
                    }
                )
            return {"reachable": True, "version": version, "models": models}

        @r.get("/models")
        async def names(_: User = Depends(require_admin), c: Context = Depends(ctx)):
            """Names for the Load list: also there when the Model library plugin is off."""
            try:
                tags = await ollama_get(c, "/api/tags")
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(502, "ollama_error:" + type(exc).__name__) from exc
            return {"models": sorted(m["name"] for m in tags.get("models") or [] if m.get("name"))}

        @r.get("/history")
        def history(hours: Hours = 24, _: User = Depends(current_user), c: Context = Depends(ctx)):
            now = time.time()
            return c.db.series("ollama.vram.", now - hours * 3600, now)

        @r.post("/load")
        async def load(body: LoadIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
            from .models import MODEL_RE

            if not MODEL_RE.match(body.model):
                raise HTTPException(400, "bad_model_name")
            # Ollama wants -1 as a number ("-1" as text has no unit and is refused).
            req = {"model": body.model, "keep_alive": -1 if body.keep_alive == "-1" else body.keep_alive}
            res = await ollama_post(c, "/api/generate", {**req, "stream": False}, 300)
            if res.status_code == 400 and "does not support generate" in res.text:  # an embedding model
                res = await ollama_post(c, "/api/embed", {**req, "input": "."}, 300)
            c.db.audit(user.username, "model_load", {"model": body.model, "status": res.status_code})
            if res.status_code != 200:
                raise HTTPException(502, "ollama_error:" + res.text[:300])
            return {"ok": True}

        @r.post("/unload")
        async def unload(body: UnloadIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
            if body.confirm.strip() != body.model:
                raise HTTPException(400, "confirm_mismatch")
            res = await ollama_post(c, "/api/generate", {"model": body.model, "keep_alive": 0, "stream": False}, 60)
            c.db.audit(user.username, "model_unload", {"model": body.model, "status": res.status_code})
            if res.status_code != 200:
                raise HTTPException(502, "ollama_error:" + res.text[:300])
            return {"ok": True}

        return r
