"""Model library plugin: list, download (pull) with a disk-space estimate, delete with confirmation."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import time
from pathlib import Path
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..context import Context, User, ctx, current_user, require_admin
from . import Plugin
from .ollama import ollama_get

MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:-]{0,199}\Z")  # \Z: "$" would accept a trailing newline
ENDED = {"success", "error", "cancelled"}
SHOW_ENDED_S = 600
REGISTRY = "https://registry.ollama.ai"


def split_name(model: str) -> tuple[str, str] | None:
    """'qwen3:8b' -> ('library/qwen3', '8b'); 'user/m' -> ('user/m','latest'); other registries -> None."""
    name, _, tag = model.partition(":")
    tag = tag or "latest"
    if name.count("/") > 1 or "." in name.split("/")[0] or ".." in model:
        return None
    if "/" not in name:
        name = "library/" + name
    return name, tag


def ollama_is_local(c: Context) -> bool:
    host = (urlparse(c.settings.ollama_url).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1", ""}


def hidden_dirs(mountinfo: str = "/proc/self/mountinfo") -> list[str]:
    """Directories that systemd covers for this service (ProtectHome=yes: /root, /home, /run/user)."""
    try:
        rows = [ln.split() for ln in Path(mountinfo).read_text().splitlines()]
    except OSError:
        return []
    return [r[4] for r in rows if len(r) > 4 and "/systemd/inaccessible/" in r[3]]


def disk_free(c: Context) -> int | None:
    """Free bytes on the filesystem holding the models. The models dir itself may not be readable
    for our user (Ollama's home is often 0700), so fall back to the nearest readable parent."""
    # Not configured (e.g. Ollama not installed yet): use Ollama's default location, which lands on
    # the root filesystem where Ollama will put its models. A remote Ollama: this disk says nothing.
    if not ollama_is_local(c) and not c.settings.ollama_models_dir:
        return None
    d = c.settings.ollama_models_dir or "/usr/share/ollama/.ollama/models"
    if any(Path(d).is_relative_to(h) for h in hidden_dirs()):
        return None  # systemd hides it from this service: what we would measure is another disk
    for p in (Path(d), *Path(d).parents):
        try:
            return shutil.disk_usage(p).free
        except OSError:
            continue
    return None


class ModelIn(BaseModel):
    model: str = Field(min_length=1, max_length=200)


class PullIn(ModelIn):
    force: bool = False  # download even when the size check says it does not fit


class DeleteIn(ModelIn):
    confirm: str = Field(max_length=200)


class ModelsPlugin(Plugin):
    id = "models"
    version = "0.1.0"
    order = 20
    name = {"en": "Model library", "nl": "Modelbibliotheek"}
    description = {
        "en": "All downloaded models, download new ones with a disk estimate, delete with confirmation.",
        "nl": "Alle gedownloade modellen, nieuwe downloaden met schijfschatting, verwijderen met bevestiging.",
    }
    i18n = {
        "en": {
            "library": "Downloaded models",
            "size": "Size",
            "family": "Family",
            "params": "Parameters",
            "quant": "Quantisation",
            "modified": "Modified",
            "pull": "Download model",
            "pull_hint": "Name as on ollama.com, e.g. llama3.2:3b",
            "estimate": "Check size",
            "est_size": "Download size",
            "free": "Free disk space",
            "unknown": "unknown",
            "same_as": "same files as {name}",
            "pull_start": "Download",
            "delete": "Delete",
            "delete_confirm": "Type the model name to delete it from disk. This cannot be undone.",
            "loaded_refuse": "Unload this model first.",
            "progress": "Downloads",
            "last_used": "Last used by",
            "last_used_hint": (
                "Ollama's log does not say which model a client used. Turn on the metering proxy (Usage) to see it here."
            ),
            "not_enough": "Not enough free disk space",
            "ps_starting": "Starting",
            "ps_manifest": "Fetching manifest",
            "ps_downloading": "Downloading",
            "ps_verifying": "Verifying",
            "ps_writing": "Writing manifest",
            "ps_cleanup": "Cleaning up",
            "ps_success": "Done",
            "ps_error": "Failed",
            "ps_cancelled": "Cancelled",
            "cancel": "Cancel",
            "download_anyway": "Download anyway",
        },
        "nl": {
            "library": "Gedownloade modellen",
            "size": "Grootte",
            "family": "Familie",
            "params": "Parameters",
            "quant": "Kwantisatie",
            "modified": "Gewijzigd",
            "pull": "Model downloaden",
            "pull_hint": "Naam zoals op ollama.com, bv. llama3.2:3b",
            "estimate": "Grootte nakijken",
            "est_size": "Downloadgrootte",
            "free": "Vrije schijfruimte",
            "unknown": "onbekend",
            "same_as": "zelfde bestanden als {name}",
            "pull_start": "Downloaden",
            "delete": "Verwijderen",
            "delete_confirm": "Typ de modelnaam om hem van schijf te verwijderen. Dit kan niet ongedaan.",
            "loaded_refuse": "Ontlaad dit model eerst.",
            "progress": "Downloads",
            "last_used": "Laatst gebruikt door",
            "last_used_hint": (
                "Het Ollama-log zegt niet welk model een client gebruikte. Zet de meetproxy aan (Gebruik) om het hier te zien."
            ),
            "not_enough": "Niet genoeg vrije schijfruimte",
            "ps_starting": "Starten",
            "ps_manifest": "Manifest ophalen",
            "ps_downloading": "Downloaden",
            "ps_verifying": "Controleren",
            "ps_writing": "Manifest wegschrijven",
            "ps_cleanup": "Opruimen",
            "ps_success": "Klaar",
            "ps_error": "Mislukt",
            "ps_cancelled": "Geannuleerd",
            "cancel": "Annuleren",
            "download_anyway": "Toch downloaden",
        },
    }

    def router(self) -> APIRouter:
        r = APIRouter(tags=["models"])

        @r.get("/list")
        async def list_models(_: User = Depends(current_user), c: Context = Depends(ctx)):
            try:
                tags = await ollama_get(c, "/api/tags")
            except Exception as exc:  # noqa: BLE001
                return {"reachable": False, "error": type(exc).__name__, "models": [], "free": disk_free(c)}
            names = {m.get("name") or "" for m in tags.get("models", [])}
            usage = await asyncio.to_thread(last_used, c, names | {n.removesuffix(":latest") for n in names})
            models = []
            for m in tags.get("models", []):
                d = m.get("details", {})
                models.append(
                    {
                        "name": m.get("name"),
                        "digest": m.get("digest"),
                        "size": m.get("size"),
                        "modified_at": m.get("modified_at"),
                        "family": d.get("family"),
                        "parameter_size": d.get("parameter_size"),
                        "quantization_level": d.get("quantization_level"),
                        "last_used": usage.get(m.get("name")),
                    }
                )
            models.sort(key=lambda x: x["name"] or "")
            # Two tags of the same model (e.g. x:8b and x:latest) share one blob on disk: count it once and mark
            # the extra tag with the name it shares its files with. Usage of either tag counts for both.
            first: dict[str, dict] = {}
            for m in models:
                if (n := m["name"] or "").endswith(":latest") and not m["last_used"]:
                    m["last_used"] = usage.get(n.removesuffix(":latest"))
                key = m["digest"] or m["name"]
                if key in first:
                    m["same_as"] = first[key]["name"]
                    newest = max((first[key]["last_used"], m["last_used"]), key=lambda u: (u or {}).get("ts") or 0)
                    first[key]["last_used"] = m["last_used"] = newest
                else:
                    first[key] = m
            total = sum((m["size"] or 0) for m in first.values())
            return {"reachable": True, "models": models, "unique": len(first), "total": total, "free": disk_free(c)}

        @r.post("/estimate")
        async def estimate(body: ModelIn, _: User = Depends(require_admin), c: Context = Depends(ctx)):
            if not MODEL_RE.match(body.model):
                raise HTTPException(400, "bad_model_name")
            return await estimate_size(c, body.model)

        @r.post("/pull")
        async def pull(body: PullIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
            if not MODEL_RE.match(body.model):
                raise HTTPException(400, "bad_model_name")
            pulls = c.state.setdefault("pulls", {})
            before = pulls.get(body.model)
            if before and before["status"] not in ENDED:
                raise HTTPException(409, "already_pulling")
            # Taken before the size check (which waits for the registry), so a second click cannot start it again.
            mine = pulls[body.model] = {
                "status": "starting",
                "completed": 0,
                "total": 0,
                "started": time.time(),
                "by": user.username,
            }
            try:
                fits = None
                if not body.force:
                    try:
                        fits = (await estimate_size(c, body.model))["fits"]
                    except HTTPException:
                        pass  # unknown to the registry here: let Ollama decide
                if pulls.get(body.model) is not mine:  # cancelled during the size check
                    return {"ok": True}
                if fits is False:
                    raise HTTPException(409, "not_enough_space")
                c.db.audit(user.username, "model_pull", {"model": body.model})
            except BaseException:
                if pulls.get(body.model) is mine:
                    pulls.pop(body.model)
                    if before:
                        pulls[body.model] = before
                raise
            task = asyncio.create_task(_pull(c, body.model))
            c.state.setdefault("pull_tasks", {})[body.model] = task
            return {"ok": True}

        @r.post("/pulls/cancel")
        async def cancel(body: ModelIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
            task = c.state.get("pull_tasks", {}).get(body.model)
            if task is not None and not task.done():
                task.cancel()
            elif (c.state.get("pulls", {}).get(body.model) or {}).get("status") == "starting":
                c.state["pulls"].pop(body.model)  # still in the size check: it stops there
            else:
                raise HTTPException(404, "not_found")
            c.db.audit(user.username, "model_pull_cancel", {"model": body.model})
            return {"ok": True}

        @r.get("/pulls")
        def pulls(_: User = Depends(current_user), c: Context = Depends(ctx)):
            # A finished download stays in view for a while, then the list is empty again.
            now, pulls = time.time(), c.state.get("pulls", {})
            for name, p in list(pulls.items()):
                if p["status"] in ENDED and now - p.get("finished", now) > SHOW_ENDED_S:
                    pulls.pop(name, None)
            return pulls

        @r.post("/delete")
        async def delete(body: DeleteIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
            if body.confirm.strip() != body.model:
                raise HTTPException(400, "confirm_mismatch")
            try:
                ps = await ollama_get(c, "/api/ps")
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(502, "ollama_error:" + type(exc).__name__) from exc
            want = body.model if ":" in body.model.rsplit("/", 1)[-1] else body.model + ":latest"
            if any(m.get("name") in (body.model, want) for m in ps.get("models", [])):
                raise HTTPException(409, "model_loaded")
            res = await c.http.request(
                "DELETE", c.settings.ollama_url.rstrip("/") + "/api/delete", json={"model": body.model}, timeout=60
            )
            c.db.audit(user.username, "model_delete", {"model": body.model, "status": res.status_code})
            if res.status_code != 200:
                raise HTTPException(502, "ollama_error:" + res.text[:300])
            return {"ok": True}

        return r


def last_used(c: Context, names: set[str]) -> dict[str, dict]:
    """{model: {client, ts}}: the newest request per model, one index lookup each."""
    out = {}
    for name in names:
        row = c.db.one("SELECT client, ts FROM requests WHERE model=? ORDER BY ts DESC LIMIT 1", (name,))
        if row:
            out[name] = {"client": row["client"], "ts": row["ts"]}
    return out


async def estimate_size(c: Context, model: str) -> dict:
    size = None
    parts = split_name(model)
    if parts:
        try:
            res = await c.http.get(
                f"{REGISTRY}/v2/{parts[0]}/manifests/{parts[1]}",
                headers={"Accept": "application/vnd.docker.distribution.manifest.v2+json"},
                timeout=15,
            )
            if res.status_code == 200:
                man = res.json()
                size = sum(layer.get("size", 0) for layer in man.get("layers", []))
                size += man.get("config", {}).get("size", 0)
            elif res.status_code == 404:
                raise HTTPException(404, "model_not_found")
        except HTTPException:
            raise
        except Exception:  # noqa: BLE001
            size = None
    free = disk_free(c)
    fits = None if size is None or free is None else size < free
    return {"model": model, "size": size, "free": free, "fits": fits}


async def _pull(c: Context, model: str) -> None:
    st = c.state["pulls"][model]
    try:
        async with c.http.stream(
            "POST", c.settings.ollama_url.rstrip("/") + "/api/pull", json={"model": model, "stream": True}, timeout=None
        ) as res:
            if res.status_code != 200:
                st.update(status="error", error=(await res.aread()).decode(errors="replace")[:300])
                return
            async for line in res.aiter_lines():
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if "error" in ev:
                    st.update(status="error", error=str(ev["error"])[:300])
                    return
                st["status"] = ev.get("status", st["status"])
                if ev.get("total"):
                    st["total"], st["completed"] = ev["total"], ev.get("completed", 0)
        if st["status"] != "error":
            st["status"] = "success"
    except asyncio.CancelledError:
        st.update(status="cancelled")
    except Exception as exc:  # noqa: BLE001
        st.update(status="error", error="ollama_error:" + type(exc).__name__)
    finally:
        st["finished"] = time.time()
