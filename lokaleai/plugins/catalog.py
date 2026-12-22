"""Catalog plugin: install extra AI services (Docker Compose stacks) on this box.

The catalog ships with the release (lokaleai/catalog/<id>/manifest.json + compose.yml). Installing
goes through the root helper, which only copies catalog entries and only writes declared variables.
Installed services are added to the Services plugin automatically.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..context import Context, User, ctx, current_user, require_admin, setting_lock
from ..helper import call as helper_call
from ..helper import failure_text, value_ok
from . import Plugin
from .detect import all_names, listening_ports
from .services import forget_status, plugin_for, rows_of, units_active

CATALOG_DIR = Path(__file__).resolve().parent.parent / "catalog"


def check_env(m: dict, given: dict[str, str], installed: dict | None = None) -> dict[str, str]:
    """Validate against the manifest. Returns only declared keys; secrets left empty keep their old value."""
    out = {}
    for var in m.get("env", []):
        key = var["key"]
        if key in given:
            val = str(given[key])
        elif installed is not None:
            continue  # keep current value (helper reads it from .env)
        else:
            val = str(var.get("default", ""))
        if not value_ok({**var, **({"type": "port"} if is_port_var(m, key) else {})}, val, m.get("port_var")):
            raise HTTPException(400, f"bad_value:{key}")
        out[key] = val
    return out


def is_port_var(m: dict, key: str) -> bool:
    return key == m.get("port_var") or any(v.get("key") == key and v.get("type") == "port" for v in m.get("env", []))


def native_unit(m: dict) -> str:
    """The systemd unit of a natively installed entry (e.g. ollama.service)."""
    units = (m.get("detect") or {}).get("units") or []
    return units[0] if m.get("kind") == "native" and units else ""


def public_env(m: dict, env: dict[str, str], old: dict | None = None) -> dict:
    """What we keep in the database: plain values, and for secrets only whether they are set."""
    old = old or {}
    out = {}
    for var in m.get("env", []):
        key = var["key"]
        if var.get("secret"):
            out[key] = True if env.get(key) else bool(old.get(key))
        elif key in env:
            out[key] = env[key]
        elif key in old:
            out[key] = old[key]
    return out


def load_catalog(base: Path = CATALOG_DIR) -> dict[str, dict]:
    out = {}
    if base.exists():
        for d in sorted(base.iterdir()):
            try:
                m = json.loads((d / "manifest.json").read_text())
                if m.get("id") == d.name:
                    out[d.name] = m
            except (OSError, ValueError):
                continue
    return out


def shown(m: dict, installed: bool, present: dict | None, services: list[dict]) -> bool:
    """Leave out what cannot be installed from here (an app with its own installer, an image that is not public)
    unless it is on this machine."""
    if m.get("kind") != "adopt" and not m.get("hidden"):
        return True
    if installed:
        return True
    if not (present and present["running"]):
        return False
    # Found by port only: that can be any program, so the Services list has to know it under this name too.
    names = all_names((m.get("name") or {}).values())
    return any(v == "active" for v in present["units"].values()) or any(
        plugin_for(s) == m["id"] and (s.get("name") or "").lower() in names for s in services
    )


async def answers(c: Context, m: dict, port: int) -> bool:
    """Whether what listens on this port really is this entry: its health page answers. Any program can use a port."""
    health = m.get("health") or ""
    url = health if health.startswith("http") else f"http://127.0.0.1:{port}{health}"
    try:
        return 200 <= (await c.http.get(url, timeout=3)).status_code < 300
    except Exception:  # noqa: BLE001
        return False


async def presence(c: Context, m: dict, ports: set[int], states: dict[str, str] | None = None) -> dict:
    """Is this catalog entry already on the machine (installed some other way)? By unit or port."""
    det = m.get("detect") or {}
    if states is None:
        states = await units_active(set(det.get("units") or []))
    units = {u: states.get(u, "unknown") for u in det.get("units") or []}
    port_hits = [p for p in det.get("ports") or [] if p in ports]
    active = any(v == "active" for v in units.values())
    if port_hits and not active and m.get("health"):
        port_hits = [p for p in port_hits if await answers(c, m, p)]
    running = active or bool(port_hits)
    if m.get("kind") == "adopt" and units:
        running = active  # a port alone can be anyone's
    return {"running": running, "units": units, "ports": port_hits}


class InstallIn(BaseModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,40}$")
    env: dict[str, str] = Field(default_factory=dict)


class ConfigureIn(BaseModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,40}$")
    env: dict[str, str] = Field(default_factory=dict)


class RemoveIn(BaseModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,40}$")
    confirm: str = Field(max_length=60)
    purge: bool = False


class CatalogPlugin(Plugin):
    id = "catalog"
    version = "0.1.0"
    order = 60
    name = {"en": "Plugins", "nl": "Plugins"}
    description = {
        "en": "Every feature is a plugin. Turn built-in plugins on or off, and install extra AI services as plugins.",
        "nl": "Elke functie is een plugin. Ingebouwde plugins aan- of uitzetten en extra AI-diensten installeren als plugin.",
    }
    i18n = {
        "en": {
            "builtin": "Active plugins",
            "on_machine": "On this machine",
            "present": "Running on this machine",
            "absent": "Not on this machine",
            "managed_in_services": "Start, stop and restart under Services",
            "protected_note": "Protected: shown only, managed by its own project",
            "update": "Update",
            "not_installable_yet": "Not installable from here yet",
            "kind_native": "native",
            "kind_adopt": "existing app",
            "kind_compose": "container",
            "available": "Available to install",
            "on": "On",
            "settings_in_admin": "Settings: Admin",
            "installed": "Installed",
            "install": "Install",
            "remove": "Remove",
            "purge": "Also delete its data",
            "image": "Image",
            "size": "Download",
            "remove_confirm": "Type the id to remove this service. Its container stops.",
            "remove_confirm_native": "Type the id to remove this app. The service and program are removed; models stay.",
            "update_confirm": "Type the id to update {name}.",
            "update_compose": "Pull newer images and restart (settings and data stay)",
            "keep_current": "empty = keep the current value",
            "recovered": "found back on disk",
            "busy": "Working…",
            "helper_missing": "The root helper is not running, so nothing can be installed. It comes with the installer.",
            "helper_docker": (
                "HomeNeuron runs in a container and cannot install programs on the host. "
                "Install Ollama on the host (ollama.com/download) and set LAI_OLLAMA_URL to its address."
            ),
            "cannot_here": "Not possible here: see the message above.",
            "install_confirm": "Install {name} on this machine? The installation runs as root{size}.",
            "install_size": " and downloads about {n} GB",
            "starting": "Starting…",
            "gpu": "GPU",
            "cpu": "CPU",
            "port": "Port",
            "settings": "Settings",
            "save_restart": "Save and restart",
            "secret_set": "set (leave empty to keep)",
            "secret_empty": "not set",
        },
        "nl": {
            "builtin": "Actieve plugins",
            "on_machine": "Op deze machine",
            "present": "Draait op deze machine",
            "absent": "Niet op deze machine",
            "managed_in_services": "Starten, stoppen en herstarten onder Diensten",
            "protected_note": "Beschermd: alleen getoond, beheerd door zijn eigen project",
            "update": "Bijwerken",
            "not_installable_yet": "Nog niet van hieruit te installeren",
            "kind_native": "native",
            "kind_adopt": "bestaande app",
            "kind_compose": "container",
            "available": "Beschikbaar om te installeren",
            "on": "Aan",
            "settings_in_admin": "Instellingen: Beheer",
            "installed": "Geïnstalleerd",
            "install": "Installeren",
            "remove": "Verwijderen",
            "purge": "Ook de gegevens wissen",
            "image": "Image",
            "size": "Download",
            "remove_confirm": "Typ de id om deze dienst te verwijderen. De container stopt.",
            "remove_confirm_native": "Typ de id om deze app te verwijderen. Dienst en programma gaan weg; modellen blijven.",
            "update_confirm": "Typ de id om {name} bij te werken.",
            "update_compose": "Nieuwere images ophalen en herstarten (instellingen en data blijven)",
            "keep_current": "leeg = huidige waarde houden",
            "recovered": "teruggevonden op schijf",
            "busy": "Bezig…",
            "helper_missing": "De root-helper draait niet, dus installeren kan niet. Hij komt mee met de installer.",
            "helper_docker": (
                "HomeNeuron draait in een container en kan geen programma's op de host installeren. "
                "Installeer Ollama op de host (ollama.com/download) en zet LAI_OLLAMA_URL op dat adres."
            ),
            "cannot_here": "Kan hier niet: zie de melding hierboven.",
            "install_confirm": "{name} op deze machine installeren? De installatie draait als root{size}.",
            "install_size": " en downloadt ongeveer {n} GB",
            "starting": "Starten…",
            "gpu": "GPU",
            "cpu": "CPU",
            "port": "Poort",
            "settings": "Instellingen",
            "save_restart": "Opslaan en herstarten",
            "secret_set": "ingesteld (leeg laten om te houden)",
            "secret_empty": "niet ingesteld",
        },
    }

    def _installed(self, c: Context) -> dict[str, dict]:
        return c.db.get_setting("catalog.installed", {}) or {}

    def router(self) -> APIRouter:
        r = APIRouter(tags=["catalog"])

        @r.get("/list")
        async def list_(user: User = Depends(current_user), c: Context = Depends(ctx)):
            jobs = c.state.get("catalog_jobs", {})
            ping = await helper_call(c.settings.helper_socket, {"op": "ping"}, timeout=5)
            if ping.get("ok") and user.is_admin:  # reconciling writes settings and asks the root helper
                await self._reconcile(c, jobs)
            items = []
            ports = listening_ports()
            catalog = load_catalog()
            states = await units_active({u for m in catalog.values() for u in (m.get("detect") or {}).get("units") or []})
            services = [s for s in (c.db.get_setting("plugin.services", {}) or {}).get("services") or [] if isinstance(s, dict)]
            progress = await self._progress(c, jobs) if ping.get("ok") else {}
            # Ollama first (everything else needs it), then what can be installed, then apps with their own installer.
            order = sorted(catalog.items(), key=lambda x: (x[0] != "ollama", x[1].get("kind") == "adopt"))
            for cid, m in order:
                kind = m.get("kind", "compose")
                present = await presence(c, m, ports, states) if m.get("detect") else None
                if not shown(m, cid in self._installed(c), present, services):
                    continue
                job = {**jobs[cid], "progress": progress.get(cid)} if cid in jobs else None
                installed = self._installed(c)  # read after the job state, so "done" always comes with its result
                items.append({**m, "kind": kind, "installed": installed.get(cid), "job": job, "present": present})
            return {"helper": bool(ping.get("ok")), "items": items}

        @r.get("/progress")
        async def progress(_: User = Depends(require_admin), c: Context = Depends(ctx)):
            """Only the running jobs, for the progress bar."""
            jobs = c.state.get("catalog_jobs", {})
            state = await self._progress(c, jobs)
            return {i: {"status": j["status"], "progress": state.get(i)} for i, j in jobs.items()}

        @r.post("/install")
        async def install(body: InstallIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
            m = load_catalog().get(body.id)
            if m is None:
                raise HTTPException(404, "not_in_catalog")
            kind = m.get("kind", "compose")
            if kind == "adopt":
                raise HTTPException(400, "not_installable")
            if body.id in self._installed(c) or (m.get("detect") and (await presence(c, m, listening_ports()))["running"]):
                raise HTTPException(409, "already_installed")
            env = check_env(m, body.env)
            port = env.get(m.get("port_var") or "")
            used = {int(port)} if port else set((m.get("detect") or {}).get("ports") or []) if kind == "native" else set()
            if busy := sorted(used & listening_ports()):
                raise HTTPException(409, f"port_in_use:{busy[0]}")
            jobs = c.state.setdefault("catalog_jobs", {})
            if jobs.get(body.id, {}).get("status") == "running":
                raise HTTPException(409, "busy")
            jobs[body.id] = {"status": "running", "action": "install", "started": time.time()}
            c.db.audit(user.username, "catalog_install", {"id": body.id})
            c.state.setdefault("tasks", set()).add(asyncio.create_task(self._install(c, m, env)))
            return {"ok": True}

        @r.post("/configure")
        async def configure(body: ConfigureIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
            m = load_catalog().get(body.id)
            installed = self._installed(c)
            if m is None or body.id not in installed:
                raise HTTPException(404, "not_installed")
            env = check_env(m, body.env, installed[body.id])
            res = await helper_call(c.settings.helper_socket, {"op": "configure", "id": body.id, "env": env}, timeout=1900)
            c.db.audit(user.username, "catalog_configure", {"id": body.id, "keys": sorted(env), "ok": res.get("ok")})
            if not res.get("ok"):
                raise HTTPException(502, failure_text(res))
            # Read again: an install or removal may have finished while the helper was busy.
            installed = self._installed(c)
            if entry := installed.get(body.id):
                entry["env"] = public_env(m, env, entry.get("env"))
                c.db.set_setting("catalog.installed", installed)
                await self._add_service(c, m, entry["env"])
            return {"ok": True}

        @r.post("/update")
        async def update(body: InstallIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
            """Native entries: run the shipped update script (e.g. a newer Ollama; models and settings stay).
            Container entries: pull newer images and recreate the stack (settings and volumes stay)."""
            m = load_catalog().get(body.id)
            kind = (m or {}).get("kind", "compose")
            if m is None or kind == "adopt" or (kind == "compose" and body.id not in self._installed(c)):
                raise HTTPException(400, "not_updatable")
            env = check_env(m, body.env) if kind == "native" else {}
            jobs = c.state.setdefault("catalog_jobs", {})
            if jobs.get(body.id, {}).get("status") == "running":
                raise HTTPException(409, "busy")
            jobs[body.id] = {"status": "running", "action": "update", "started": time.time()}
            c.db.audit(user.username, "catalog_update", {"id": body.id})

            async def run() -> None:
                if kind == "native":
                    req = {"op": "script", "id": body.id, "action": "update", "env": env}
                else:
                    req = {"op": "update", "id": body.id}
                res = await helper_call(c.settings.helper_socket, req)
                ok = bool(res.get("ok"))
                err = None if ok else failure_text(res)
                jobs[body.id].update(finished=time.time(), status="done" if ok else "error", error=err)
                if ok and body.id in self._installed(c):
                    installed = self._installed(c)
                    installed[body.id]["updated"] = time.time()
                    c.db.set_setting("catalog.installed", installed)

            c.state.setdefault("tasks", set()).add(asyncio.create_task(run()))
            return {"ok": True}

        @r.post("/remove")
        async def remove(body: RemoveIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
            if body.confirm.strip() != body.id:
                raise HTTPException(400, "confirm_mismatch")
            m = load_catalog().get(body.id) or {}
            if m.get("kind") == "adopt":
                raise HTTPException(400, "not_installable")
            if m.get("kind") == "native":
                req = {"op": "script", "id": body.id, "action": "uninstall", "env": {}}
            else:
                req = {"op": "uninstall", "id": body.id, "purge": body.purge}
            res = await helper_call(c.settings.helper_socket, req)
            c.db.audit(user.username, "catalog_remove", {"id": body.id, "purge": body.purge, "ok": res.get("ok")})
            if not res.get("ok") and res.get("error") != "not_installed":
                raise HTTPException(502, failure_text(res))
            installed = self._installed(c)
            installed.pop(body.id, None)
            c.db.set_setting("catalog.installed", installed)
            await self._remove_service(c, body.id)
            return {"ok": True}

        return r

    async def _progress(self, c: Context, jobs: dict) -> dict[str, dict]:
        """{id: {pct, line}} for the jobs that run now, from the root helper that runs them."""
        ids = [i for i, j in jobs.items() if j.get("status") == "running"]
        if not ids:
            return {}
        res = await helper_call(c.settings.helper_socket, {"op": "progress"}, timeout=5)
        return {i: p for i, p in (res.get("jobs") or {}).items() if i in ids}

    async def _install(self, c: Context, m: dict, env: dict) -> None:
        job = c.state["catalog_jobs"][m["id"]]
        if m.get("kind") == "native":
            req = {"op": "script", "id": m["id"], "action": "install", "env": env}
        else:
            req = {"op": "install", "id": m["id"], "env": env}
        res = await helper_call(c.settings.helper_socket, req)
        job["finished"] = time.time()
        if not res.get("ok"):
            job.update(status="error", error=failure_text(res))
            return
        installed = self._installed(c)
        installed[m["id"]] = {"at": time.time(), "env": public_env(m, env)}
        c.db.set_setting("catalog.installed", installed)
        await self._add_service(c, m, env)
        job["status"] = "done"

    async def _reconcile(self, c: Context, jobs: dict) -> None:
        """A stack on disk that the database does not know (e.g. the app restarted during an install)."""
        res = await helper_call(c.settings.helper_socket, {"op": "installed"}, timeout=10)
        if not res.get("ok"):
            return
        cat = load_catalog()
        ids = [i for i in res.get("ids") or [] if i in cat and jobs.get(i, {}).get("status") != "running"]
        for cid in ids:
            entry = self._installed(c).get(cid)
            # Known and complete. (Entries found back by older versions have no settings: those are read now.)
            if entry and (entry.get("env") or not entry.get("recovered") or not cat[cid].get("env")):
                continue
            got = await helper_call(c.settings.helper_socket, {"op": "settings", "id": cid}, timeout=10)
            if not got.get("ok") and entry:
                continue
            installed = self._installed(c)
            installed[cid] = {"at": time.time(), "recovered": True, **(entry or {}), "env": got.get("env") or {}}
            c.db.set_setting("catalog.installed", installed)
            await self._add_service(c, cat[cid], installed[cid]["env"])

    async def _add_service(self, c: Context, m: dict, env: dict) -> None:
        async with setting_lock(c, "plugin.services"):
            self._add_service_now(c, m, env)

    def _add_service_now(self, c: Context, m: dict, env: dict) -> None:
        stored = c.db.get_setting("plugin.services", {}) or {}
        prev = next((s for s in rows_of(stored) if s.get("catalog") == m["id"]), {})
        services = [s for s in rows_of(stored) if s.get("catalog") != m["id"]]
        port = str(env.get(m.get("port_var") or "", ""))
        health = m.get("health") or ""
        if health.startswith("http"):
            url = health
        else:
            # Bound to one address: the health page only answers there.
            bind = str(env.get("BIND") or "")
            host = "127.0.0.1" if bind in ("", "0.0.0.0") else bind
            url = f"http://{host}:{port}{health}" if port and health else ""
        name = m["name"].get("en") if isinstance(m.get("name"), dict) else m["id"]
        desc = m.get("description") or {}
        # Empty purpose: the Services page shows the manifest description in the UI language.
        purpose = prev.get("purpose") or ("" if isinstance(desc, dict) else str(desc))
        kept = {k: prev[k] for k in ("used_by", "edited") if k in prev}
        services.append({**kept, "name": prev.get("name") or name, "url": url, "unit": native_unit(m),
                         "client": prev.get("client") or name, "catalog": m["id"], "purpose": purpose})  # fmt: skip
        stored["services"] = services
        c.db.set_setting("plugin.services", stored)
        forget_status(c)

    async def _remove_service(self, c: Context, cid: str) -> None:
        async with setting_lock(c, "plugin.services"):
            stored = c.db.get_setting("plugin.services", {}) or {}
            stored["services"] = [s for s in rows_of(stored) if s.get("catalog") != cid]
            c.db.set_setting("plugin.services", stored)
            forget_status(c)
