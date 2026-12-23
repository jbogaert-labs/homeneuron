"""Plugin system.

Every feature is a plugin. A plugin has an id, translated name/description, an optional
API router (mounted at /api/p/<id>), an optional collector that runs every interval,
a settings schema (rendered as a form under Admin > Plugins) and a UI module
(static JS, loaded by the shell). Built-in plugins live in this package; external
plugins can be installed as a zip from the dashboard (admin + MFA, opt-in via
LAI_ALLOW_EXTERNAL_PLUGINS) into <data>/plugins/<id>/.
"""

from __future__ import annotations

import asyncio
import importlib
import importlib.util
import io
import json
import logging
import math
import re
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException

from ..context import Context, ctx
from ..db import is_disk_full

log = logging.getLogger("lokaleai.plugins")

PLUGIN_ID = re.compile(r"^[a-z][a-z0-9_-]{1,31}\Z")


ROW_TEXTS = ("name", "url", "unit", "client", "used_by", "catalog")  # texts of a row with shape "named"


def fits(field: dict[str, Any], value: Any) -> bool:
    """Whether a value has the type (and for json the shape) that the setting declares."""
    kind, shape = field.get("type"), field.get("shape")
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if kind != "json":
        return True
    if not isinstance(value, (list, dict)):
        return False
    try:
        json.dumps(value, allow_nan=False)
    except (ValueError, RecursionError):
        return False
    if shape == "map":
        return isinstance(value, dict) and all(isinstance(v, str) for v in value.values())
    if shape == "strings":
        return isinstance(value, list) and all(isinstance(v, str) for v in value)
    if shape in ("objects", "named"):
        if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
            return False
        return shape == "objects" or all(
            v.get("name") and all(isinstance(v[k], str) for k in ROW_TEXTS if v.get(k) is not None) for v in value
        )
    return True


def texts_only(row: dict[str, Any]) -> dict[str, Any]:
    """A row without the values that should be a text but are not."""
    return {k: v for k, v in row.items() if k not in ROW_TEXTS or v is None or isinstance(v, str)}


def usable(field: dict[str, Any], value: Any) -> Any:
    """What can be used of a stored value (saved by an older version or by hand): only the parts that do not fit are
    left out, so one wrong entry does not hide the others. The default when nothing of it can be used."""
    if value is None or fits(field, value):
        return value
    shape = field.get("shape")
    if field.get("type") == "json" and shape == "map" and isinstance(value, dict):
        return {k: v for k, v in value.items() if fits(field, {k: v})}
    if field.get("type") == "json" and shape and shape != "map" and isinstance(value, list):
        if shape == "named":  # a wrong text is left out, the row stays
            value = [texts_only(x) for x in value if isinstance(x, dict)]
        return [x for x in value if fits(field, [x])]
    return field.get("default")


class Plugin:
    id: str = ""
    version: str = "0.0.0"
    name: dict[str, str] = {}
    description: dict[str, str] = {}
    default_enabled: bool = True
    interval: int | None = None  # seconds; None = no collector
    order: int = 100
    # [{key, type: text|number|bool|json|textarea, label:{en,nl}, default, shape}]
    # shape (json only, optional): "map" = {text: text}, "strings" = [text], "objects" = [{...}], "named" = the same,
    # each with a name. Other values are refused when saved.
    settings_schema: list[dict[str, Any]] = []
    i18n: dict[str, dict[str, str]] = {}
    builtin: bool = True
    ui_path: Path | None = None  # for external plugins

    def router(self) -> APIRouter | None:
        return None

    async def collect(self, c: Context) -> None:  # pragma: no cover - default noop
        return None

    def config(self, c: Context) -> dict[str, Any]:
        stored = c.db.get_setting(f"plugin.{self.id}", {}) or {}
        return {f["key"]: usable(f, stored[f["key"]]) if f["key"] in stored else f.get("default") for f in self.settings_schema}

    def manifest(self, enabled: bool) -> dict[str, Any]:
        return {
            "id": self.id,
            "version": self.version,
            "name": self.name,
            "description": self.description,
            "enabled": enabled,
            "builtin": self.builtin,
            "order": self.order,
            "settings_schema": self.settings_schema,
            "i18n": self.i18n,
            "ui": f"/plugins/{self.id}.js" if self.builtin else f"/api/plugins/{self.id}/ui.js",
        }


def _builtin_plugins() -> list[Plugin]:
    from . import catalog, gpu, models, ollama, services, usage

    return [
        ollama.OllamaPlugin(),
        models.ModelsPlugin(),
        gpu.GpuPlugin(),
        usage.UsagePlugin(),
        services.ServicesPlugin(),
        catalog.CatalogPlugin(),
    ]


def _load_external(path: Path) -> Plugin | None:
    try:
        manifest = json.loads((path / "manifest.json").read_text())
        pid = manifest["id"]
        if not PLUGIN_ID.match(pid) or pid != path.name:
            raise ValueError("bad id")
        spec = importlib.util.spec_from_file_location(f"lai_ext_{pid}", path / "plugin.py")
        if spec is None or spec.loader is None:
            raise ValueError("no plugin.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        plugin: Plugin = mod.PLUGIN
        plugin.builtin = False
        plugin.ui_path = path / "ui.js"
        return plugin
    except Exception as exc:  # noqa: BLE001
        log.warning("external plugin %s not loaded: %s", path.name, exc)
        return None


class PluginRegistry:
    def __init__(self, c: Context):
        self.c = c
        self.plugins: dict[str, Plugin] = {}
        for p in _builtin_plugins():
            self.plugins[p.id] = p
        if c.settings.allow_external_plugins and c.settings.plugin_dir.exists():
            for d in sorted(c.settings.plugin_dir.iterdir()):
                if d.is_dir() and d.name not in self.plugins:
                    p = _load_external(d)
                    if p:
                        self.plugins[p.id] = p
        self._tasks: list[asyncio.Task] = []
        self._disk_full = False

    def enabled_map(self) -> dict[str, bool]:
        stored = self.c.db.get_setting("plugins.enabled", {}) or {}
        return {pid: bool(stored.get(pid, p.default_enabled)) for pid, p in self.plugins.items()}

    def is_enabled(self, pid: str) -> bool:
        return self.enabled_map().get(pid, False)

    def set_enabled(self, pid: str, value: bool) -> None:
        stored = self.c.db.get_setting("plugins.enabled", {}) or {}
        stored[pid] = value
        self.c.db.set_setting("plugins.enabled", stored)

    @staticmethod
    def _guard(pid: str):
        def guard(c: Context = Depends(ctx)) -> None:
            if not c.plugins or not c.plugins.is_enabled(pid):
                raise HTTPException(404, "plugin_disabled")

        return guard

    def mount(self, app: FastAPI) -> None:
        for pid, p in self.plugins.items():
            r = p.router()
            if r is None:
                continue
            app.include_router(r, prefix=f"/api/p/{pid}", dependencies=[Depends(self._guard(pid))])

    async def _loop(self, p: Plugin) -> None:
        while True:
            try:
                enabled = self.is_enabled(p.id)
            except Exception:  # noqa: BLE001
                enabled = False
            if enabled:
                try:
                    await p.collect(self.c)
                    self._disk_full = False
                except Exception as exc:  # noqa: BLE001
                    if is_disk_full(exc) or self.c.db.disk_full:
                        if not self._disk_full:  # once, not every 15 seconds
                            log.warning("disk full: nothing is measured until there is room again")
                        self._disk_full = True
                    else:
                        log.warning("collector %s failed: %s", p.id, exc, exc_info=True)
            await asyncio.sleep(p.interval or 60)

    def start(self) -> None:
        for p in self.plugins.values():
            if p.interval:
                self._tasks.append(asyncio.create_task(self._loop(p)))

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        self._tasks.clear()


def install_zip(c: Context, data: bytes) -> str:
    """Validate and unpack an external plugin zip. Returns the plugin id. Needs a restart to load."""
    if not c.settings.allow_external_plugins:
        raise HTTPException(403, "external_plugins_disabled")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise HTTPException(400, "bad_zip") from exc
    names = zf.namelist()
    if len(names) > 200 or sum(i.file_size for i in zf.infolist()) > 20 * 1024 * 1024:
        raise HTTPException(400, "zip_too_large")
    for n in names:
        if n.startswith("/") or ".." in Path(n).parts:
            raise HTTPException(400, "bad_path")
    if "manifest.json" not in names or "plugin.py" not in names:
        raise HTTPException(400, "manifest_or_plugin_missing")
    try:
        manifest = json.loads(zf.read("manifest.json"))
    except ValueError as exc:
        raise HTTPException(400, "bad_manifest") from exc
    pid = manifest.get("id", "") if isinstance(manifest, dict) else ""
    if not PLUGIN_ID.match(pid):
        raise HTTPException(400, "bad_id")
    if c.plugins and pid in c.plugins.plugins and c.plugins.plugins[pid].builtin:
        raise HTTPException(409, "builtin_id")
    target = c.settings.plugin_dir / pid
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    zf.extractall(target)
    return pid
