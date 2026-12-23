"""Services plugin: health, purpose and start/stop/restart of the AI services on this box."""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import json
import re
import socket
import time

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from ..context import Context, User, ctx, current_user, require_admin, setting_lock
from ..helper import DENY_RE, failure_text
from ..helper import call as helper_call
from . import Plugin, texts_only
from .detect import CATALOG, LOCAL_CLIENT, all_names, item_names, listening_ports, running_units, suggest, unit_matches


class NewService(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    url: str = Field(default="", max_length=300, pattern=r"^(https?://.+)?$")
    unit: str = Field(default="", max_length=120, pattern=r"^[A-Za-z0-9@._-]*$")
    client: str = Field(default="", max_length=80)
    # Discovery hands over a bilingual {en, nl} text for known products.
    purpose: str | dict[str, str] = Field(default="")


class EditIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    new_name: str = Field(default="", max_length=80)
    purpose: str = Field(default="", max_length=200)
    used_by: str = Field(default="", max_length=200)
    client: str = Field(default="", max_length=80)


class ForgetIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)


async def probe_known(c: Context, ports: set[int]) -> dict[int, bool | None]:
    """Check whether a known port really answers on the known health path (2xx), so a random app on
    port 8000 is not labelled as vLLM. False: something else answered. None: no answer, a problem right now (5xx) or
    a login or key is needed (401, 403), which tells nothing about what it is."""

    async def one(item: dict) -> tuple[int, bool | None]:
        try:
            res = await c.http.get(f"http://127.0.0.1:{item['port']}{item['path']}", timeout=3)
            named = item.get("text", "") in res.text[:20000].lower()  # a common port: the page has to say so itself
            return item["port"], None if res.status_code in (
                401,
                403,
            ) or res.status_code >= 500 else 200 <= res.status_code < 300 and named
        except Exception:  # noqa: BLE001
            return item["port"], None

    items = [i for i in CATALOG if i["port"] and i["port"] in ports and i.get("probe", True)]
    return dict(await asyncio.gather(*(one(i) for i in items)))


def is_protected(svc: dict, protected: list[str]) -> bool:
    """A service is protected when its name or unit contains any protected entry (case-insensitive)."""
    # An app that got a new name stays protected by an entry with its earlier name, and the other way round.
    hay = " ".join([svc.get("unit") or "", *sorted(all_names([svc.get("name")]))]).lower()
    return any(p and str(p).lower() in hay for p in protected)


def compose_state(text: str) -> str:
    """Turn `docker compose ps --format json` output (array or one object per line) into active/inactive."""
    rows: list = []
    for line in text.strip().splitlines():
        try:
            val = json.loads(line)
        except ValueError:
            continue
        rows.extend(val if isinstance(val, list) else [val])
    states = [str(r.get("State", "")).lower() for r in rows if isinstance(r, dict)]
    return "active" if states and all(st == "running" for st in states) else "inactive"


class ActionIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    action: str = Field(pattern="^(start|stop|restart)$")
    confirm: str = Field(max_length=80)


class AddIn(BaseModel):
    services: list[NewService] = Field(max_length=50)


_DNS: dict[str, tuple[float, str]] = {}


class _IpMatcher:
    """`IP_RE.match(x)`: true for a real IPv4/IPv6 address only (not for words like "cafe")."""

    @staticmethod
    def match(value: str) -> bool:
        try:
            ipaddress.ip_address(str(value or "").strip())
            return True
        except ValueError:
            return False


IP_RE = _IpMatcher()


async def host_name(ip: str) -> str:
    """Reverse DNS for an Ollama client IP (cached 1 h). Returns the short hostname or ''."""
    if not IP_RE.match(ip) or ip in ("127.0.0.1", "::1"):
        return ""
    hit = _DNS.get(ip)
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        name = (await asyncio.wait_for(asyncio.to_thread(socket.gethostbyaddr, ip), 2))[0].split(".")[0]
    except Exception:  # noqa: BLE001
        name = ""
    _DNS[ip] = (time.time() + 3600, name)
    return name


async def unit_loadstate(unit: str) -> str:
    if not unit or not all(ch.isalnum() or ch in "@._-" for ch in unit):
        return "unknown"
    try:
        proc = await asyncio.create_subprocess_exec(
            "systemctl", "show", "-p", "LoadState", "--value", unit,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        out, _ = await asyncio.wait_for(proc.communicate(), 5)
        return out.decode().strip() or "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def auto_purpose(svc: dict) -> dict | str:
    """Default "used for" text ({en, nl}) when the admin did not write one."""
    cl = svc.get("client") or svc.get("name") or ""
    if cl in ("127.0.0.1", "::1"):
        return LOCAL_CLIENT
    k = known_item(svc)
    if k and k.get("purpose"):
        return k["purpose"]
    if svc.get("unit_description"):
        return svc["unit_description"]
    if IP_RE.match(cl):
        return {"en": "Ollama client on another machine", "nl": "Ollama-client op een andere machine"}
    return ""


async def unit_info(unit: str) -> dict[str, str]:
    if not unit or not all(ch.isalnum() or ch in "@._-" for ch in unit):
        return {}
    try:
        proc = await asyncio.create_subprocess_exec(
            "systemctl", "show", "-p", "Description", "-p", "ExecStart", unit,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        out, _ = await asyncio.wait_for(proc.communicate(), 5)
    except Exception:  # noqa: BLE001
        return {}
    return dict(ln.split("=", 1) for ln in out.decode(errors="replace").splitlines() if "=" in ln)


PORT_RE = re.compile(r"(?:--port[= ]|-p |:)(\d{2,5})\b")


def exec_port(execstart: str) -> int | None:
    """Port from an ExecStart line such as `uvicorn app:app --port 8000` or `--bind 0.0.0.0:8000`."""
    for m in PORT_RE.finditer(execstart or ""):
        p = int(m.group(1))
        if 1024 <= p < 65536:
            return p
    return None


async def first_ok(c: Context, port: int) -> str:
    for path in ("/health", "/healthz", "/api/health", "/docs", "/"):
        url = f"http://127.0.0.1:{port}{path}"
        try:
            if 200 <= (await c.http.get(url, timeout=3)).status_code < 300:
                return url
        except httpx.ConnectError:
            return ""  # nothing listens: the other paths will not answer either
        except Exception:  # noqa: BLE001
            continue  # e.g. a timeout on this path: try the next one
    return ""


def plugin_for(svc: dict) -> str | None:
    """The catalog entry (plugin) this service belongs to, by unit or local port."""
    m = re.match(r"^http://127\.0\.0\.1:(\d+)", svc.get("url") or "")
    port = int(m.group(1)) if m else None
    for cid, man in _catalog_manifests().items():
        det = man.get("detect") or {}
        if (svc.get("unit") and svc["unit"] in (det.get("units") or [])) or (port and port in (det.get("ports") or [])):
            return cid
    return None


def adopt_stack(svc: dict) -> str | None:
    """Catalog id of an existing compose stack (declared in the shipped manifest) this service runs in."""
    cid = plugin_for(svc)
    man = _catalog_manifests().get(cid or "") or {}
    if man.get("kind") == "adopt" and (man.get("adopt") or {}).get("compose_dir") and not man.get("protected"):
        return cid
    return None


def client_aliases(c: Context) -> dict[str, str]:
    """Client names per IP as set in the Usage plugin."""
    usage = c.plugins.plugins.get("usage") if c.plugins else None
    names = usage.config(c).get("clients") if usage else {}
    return {k: v for k, v in (names or {}).items() if isinstance(k, str) and isinstance(v, str) and v}


def known_item(svc: dict) -> dict | None:
    """The discovery catalog entry this service corresponds to (by name or unit)."""
    name = (svc.get("name") or "").lower()
    for item in CATALOG:
        if name in item_names(item) or (svc.get("unit") and unit_matches(svc["unit"], item["units"])):
            return item
    return None


@functools.cache
def _catalog_manifests() -> dict[str, dict]:
    from .catalog import load_catalog  # lazy: the catalog plugin imports this module

    return load_catalog()


def catalog_text(svc: dict) -> dict:
    """Bilingual {en, nl} name and purpose for a service installed from the catalog (from its manifest)."""
    m = _catalog_manifests().get(svc.get("catalog") or "") or {}
    return {k: m[f] for k, f in (("name", "name"), ("purpose", "description")) if isinstance(m.get(f), dict)}


def bilingual(value, default: dict | None):
    """Use the {en, nl} default when the stored text is empty or still the English default (set by older versions)."""
    if default and (not value or value == default.get("en")):
        return default
    return value


async def units_active(units: set[str]) -> dict[str, str]:
    """{unit: state} with one systemctl call for all of them (it answers one line per unit, in order)."""
    names = sorted(u for u in units if u and u[0] != "-" and all(ch.isalnum() or ch in "@._-" for ch in u))
    if not names:
        return {}
    try:
        proc = await asyncio.create_subprocess_exec(
            "systemctl", "is-active", "--", *names, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
        )
        out, _ = await asyncio.wait_for(proc.communicate(), 5)
    except Exception:  # noqa: BLE001
        return {}
    states = out.decode(errors="replace").split()
    return dict(zip(names, states, strict=True)) if len(states) == len(names) else {}


TIDY_EVERY = 600  # seconds between automatic discovery rounds (also runs when an admin opens the page)


def forget_status(c: Context) -> None:
    """The next look at the list measures again (after an edit or an action, the shared result is out of date)."""
    c.state["svc_generation"] = c.state.get("svc_generation", 0) + 1


def rows_of(stored: dict) -> list[dict]:
    """The stored services; what is not a row, or not a text where one belongs (older version), is left out."""
    rows = stored.get("services")
    return [texts_only(s) for s in rows if isinstance(s, dict)] if isinstance(rows, list) else []


def local_port(url: str | None) -> int | None:
    m = re.match(r"^https?://(?:127\.0\.0\.1|localhost|\[::1\]):(\d+)", url or "")
    return int(m.group(1)) if m else None


def own_ports(c: Context) -> set[int]:
    s = c.settings
    return {s.port, s.tls_port, s.proxy_port if s.proxy_enabled else 0} - {0}


class ServicesPlugin(Plugin):
    id = "services"
    version = "0.2.0"
    order = 50
    interval = 60
    name = {"en": "Services", "nl": "Diensten"}
    description = {
        "en": "AI services on this machine: status, what they are for, who uses them. Start, stop, restart (not protected ones).",
        "nl": "AI-diensten op deze machine: status, waarvoor, wie ze gebruikt. Starten, stoppen, herstarten (niet beschermde).",
    }
    settings_schema = [
        {
            "key": "protected",
            "type": "json",
            "shape": "strings",
            "default": [],
            "label": {
                "en": "Protected services: never started/stopped from here (matched against name or unit)",
                "nl": "Beschermde diensten: nooit van hieruit starten/stoppen (vergeleken met naam of unit)",
            },
        },
        {
            "key": "auto_tidy",
            "type": "bool",
            "default": True,
            "label": {
                "en": "Keep the list up to date automatically (add new services, remove gone or wrong ones)",
                "nl": "Lijst automatisch bijhouden (nieuwe diensten toevoegen, verdwenen of foute weghalen)",
            },
        },
        {
            "key": "services",
            "type": "json",
            "shape": "named",
            "default": [],
            "label": {
                "en": 'Services: [{"name":"Upscaler","url":"http://127.0.0.1:7860/health","unit":"","client":"Upscaler"}]',
                "nl": 'Diensten: [{"name":"Upscaler","url":"http://127.0.0.1:7860/health","unit":"","client":"Upscaler"}]',
            },
        },
    ]
    i18n = {
        "en": {
            "none": "No services configured yet.",
            "detect": "Find services",
            "detect_hint": "Looks at listening ports, running systemd services and GPU processes. Read-only.",
            "found": "Found",
            "add_selected": "Add selected",
            "nothing_found": "Nothing new found.",
            "source": "Found via",
            "remote": "other machine",
            "start": "Start",
            "stop": "Stop",
            "restart": "Restart",
            "protected": "protected",
            "not_allowed": (
                "Not started or stopped from here: {units}. To allow it, add the name on a line of its own to "
                "/etc/lokale-ai/units.allow (as root) and reload this page."
            ),
            "helper_off": (
                "Start, Restart and Stop are not available: the root helper does not answer. "
                "Look at it with: systemctl status lokale-ai-helper"
            ),
            "action_confirm": "Type the service name to {action} it.",
            "managed_by_lai": "installed by HomeNeuron",
            "http": "HTTP",
            "unit": "systemd",
            "latency": "Response",
            "requests_24h": "Requests (24h)",
            "uptime": "Up (24h)",
            "models": "Models",
            "purpose": "Used for",
            "used_by": "Used by",
            "name_client_hint": "Unknown client: give this IP a name under Admin > Plugins > Usage (client names).",
            "local": "this machine",
            "edit": "Edit",
            "save": "Save",
            "forget": "Remove from list",
            "forget_hint": "Only removes it from this list. Nothing is stopped.",
            "client_label": "Ollama client name / IP",
            "name": "Name",
            "dismissed": "Removed from the list",
            "restore": "Allow again",
        },
        "nl": {
            "none": "Nog geen diensten ingesteld.",
            "detect": "Diensten zoeken",
            "detect_hint": "Kijkt naar open poorten, systemd-diensten en GPU-processen. Alleen lezen.",
            "found": "Gevonden",
            "add_selected": "Geselecteerde toevoegen",
            "nothing_found": "Niets nieuws gevonden.",
            "source": "Gevonden via",
            "remote": "andere machine",
            "start": "Starten",
            "stop": "Stoppen",
            "restart": "Herstarten",
            "protected": "beschermd",
            "not_allowed": (
                "Niet van hieruit te starten of stoppen: {units}. Wil je dat wel, zet de naam dan (als root) op een "
                "eigen regel in /etc/lokale-ai/units.allow en laad deze pagina opnieuw."
            ),
            "helper_off": (
                "Starten, Herstarten en Stoppen kan niet: de root-helper antwoordt niet. "
                "Bekijk hem met: systemctl status lokale-ai-helper"
            ),
            "action_confirm": "Typ de naam van de dienst om hem te {action}.",
            "managed_by_lai": "geïnstalleerd door HomeNeuron",
            "http": "HTTP",
            "unit": "systemd",
            "latency": "Antwoord",
            "requests_24h": "Requests (24u)",
            "uptime": "Online (24u)",
            "models": "Modellen",
            "purpose": "Waarvoor",
            "used_by": "Gebruikt door",
            "name_client_hint": "Onbekende client: geef dit IP een naam onder Beheer > Plugins > Gebruik (clientnamen).",
            "local": "deze machine",
            "edit": "Bewerken",
            "save": "Opslaan",
            "forget": "Uit lijst",
            "forget_hint": "Haalt hem alleen uit deze lijst. Er wordt niets gestopt.",
            "client_label": "Ollama-clientnaam / IP",
            "name": "Naam",
            "dismissed": "Uit de lijst gehaald",
            "restore": "Weer toelaten",
        },
    }

    @staticmethod
    def _store(c: Context, stored: dict) -> None:
        c.db.set_setting("plugin.services", stored)
        forget_status(c)

    async def check_all(self, c: Context, services: list[dict]) -> list[dict]:
        units = await units_active({s["unit"] for s in services if isinstance(s.get("unit"), str)})
        return await asyncio.gather(*(self.check(c, s, units) for s in services))

    async def check(self, c: Context, svc: dict, units: dict[str, str]) -> dict:
        out = {"name": svc.get("name", "?"), "http": None, "latency_ms": None, "unit": None}
        url = svc.get("url")
        if url:
            t = time.time()
            try:
                res = await c.http.get(url, timeout=5)
                out["http"] = res.status_code
            except Exception:  # noqa: BLE001
                out["http"] = 0
            out["latency_ms"] = round((time.time() - t) * 1000, 1)
        if svc.get("unit"):
            out["unit"] = units.get(svc["unit"], "unknown")
        elif svc.get("catalog"):
            res = await helper_call(c.settings.helper_socket, {"op": "compose", "id": svc["catalog"], "action": "ps"}, timeout=20)
            out["unit"] = compose_state(res.get("out", "")) if res.get("ok") else "unknown"
        out["up"] = (out["http"] is None or 200 <= (out["http"] or 0) < 500) and out["unit"] in (None, "active")
        return out

    async def tidy(self, c: Context) -> list[dict]:
        """Keep the list correct without the admin having to:
        * drop services whose systemd unit no longer exists (e.g. removed apps),
        * drop entries that discovery labelled by port number only but that do not answer like that product,
        * add newly found AI services automatically (known products and AI-looking systemd units),
        * remember the unit's own description and its port, and name client IPs by reverse DNS.
        Anything the admin removed from the list ("dismissed") is never added again; rows the admin added
        ("manual") or changed ("edited") are never removed or changed; only what is still empty is filled in. Runs under the
        services lock, so edits are not lost."""
        async with setting_lock(c, "plugin.services"):
            c.state["services_tidied"] = time.time()
            return await self._tidy(c)

    async def tidy_if_older(self, c: Context, seconds: float) -> None:
        if self.config(c).get("auto_tidy", True) and time.time() - c.state.get("services_tidied", 0) > seconds:
            await self.tidy(c)

    async def _tidy(self, c: Context) -> list[dict]:
        from .catalog import native_unit

        stored = c.db.get_setting("plugin.services", {}) or {}
        current = rows_of(stored)
        dismissed = set(stored.get("dismissed") or [])
        gone = all_names(dismissed)
        before = json.dumps(current, sort_keys=True)
        changes: list[dict] = []
        keep = []
        manifests = _catalog_manifests()
        for svc in current:
            if svc.get("catalog") and not svc.get("unit"):
                # Native catalog entries (Ollama) installed by older versions had no unit: add it.
                unit = native_unit(manifests.get(svc["catalog"]) or {})
                if unit:
                    svc["unit"] = unit
            if not (svc.get("url") or svc.get("unit") or svc.get("catalog") or svc.get("manual")):
                changes.append({"c": "removed_client", "n": svc.get("name")})
                continue
            if (svc.get("manual") or svc.get("edited")) and not IP_RE.match(svc.get("name") or ""):
                keep.append(svc)
                continue
            unit = svc.get("unit") or ""
            if unit and not svc.get("catalog") and await unit_loadstate(unit) == "not-found":
                if not svc.get("url") and not svc.get("manual"):
                    changes.append({"c": "removed_unit_gone", "n": svc.get("name"), "x": unit})
                    continue
                svc["unit"] = ""
                changes.append({"c": "unit_gone", "n": svc.get("name"), "x": unit})
            item = next((i for i in CATALOG if (svc.get("name") or "").lower() in item_names(i)), None)
            if item and svc.get("unit") and item["units"] and not unit_matches(svc["unit"], item["units"]):
                changes.append({"c": "unit_wrong", "n": svc.get("name"), "x": svc["unit"]})
                svc["unit"] = ""
            local_url = f"http://127.0.0.1:{item['port']}/" if item and item["port"] else None
            if local_url and not svc.get("unit") and not svc.get("catalog") and (svc.get("url") or "").startswith(local_url[:-1]):
                known = True if "text" in item else (await probe_known(c, {item["port"]})).get(item["port"])
                if known is False and not svc.get("manual") and not svc.get("edited"):
                    changes.append({"c": "removed_port", "n": svc.get("name"), "x": item["port"]})
                    continue
                if known:
                    svc["url"] = f"http://127.0.0.1:{item['port']}{item['path']}"
            # Same local port as a better-known entry (e.g. an old generic name for port 7860): keep one.
            port_m = re.match(r"^http://127\.0\.0\.1:(\d+)", svc.get("url") or "")
            if (
                port_m
                and not svc.get("unit")
                and not svc.get("catalog")
                and not (svc.get("manual") or svc.get("edited") or known_item(svc))
            ):
                twin = next((o for o in current if o is not svc and known_item(o)
                             and (o.get("url") or "").startswith(f"http://127.0.0.1:{port_m.group(1)}")), None)  # fmt: skip
                if twin:
                    changes.append({"c": "removed_twin", "n": svc.get("name"), "x": twin.get("name")})
                    continue
            nm = svc.get("name") or ""
            alias = client_aliases(c).get(nm) if IP_RE.match(nm) else None
            if alias:
                svc["client"] = svc.get("client") or nm
                svc["name"] = f"{alias} ({nm})"
            elif IP_RE.match(nm):
                host = await host_name(nm)
                if host:
                    svc["client"] = svc.get("client") or nm
                    svc["name"] = f"{host} ({nm})"
            keep.append(svc)

        # Auto-add what discovery recognises with confidence.
        have_units = {s.get("unit") for s in keep if s.get("unit")}
        have_names = all_names(s.get("name") for s in keep)
        have_ports = {local_port(s.get("url")) for s in keep} - {None}  # a renamed service is still the same one
        ports = listening_ports()
        found = suggest(ports, await running_units(), [], [], own_ports(c), await probe_known(c, ports))
        for f in found:
            if f.get("unknown") or f.get("remote") or "GPU" in f["source"]:
                continue
            if f["name"].lower() in have_names or (f["unit"] and f["unit"] in have_units):
                continue
            if local_port(f["url"]) in have_ports:
                continue
            if f["name"].lower() in gone or (f["unit"] and f["unit"] in dismissed):
                continue
            keep.append({"name": f["name"], "url": f["url"], "unit": f["unit"], "client": f["client"] or f["name"]})
            have_names.add(f["name"].lower())
            changes.append({"c": "added", "n": f["name"]})
        # Units: their own description and a health URL from the port in ExecStart (only while unknown).
        for svc in keep:
            unit = svc.get("unit")
            if not unit or svc.get("catalog") or (svc.get("unit_description") and svc.get("url")):
                continue
            info = await unit_info(unit)
            if info.get("Description") and not svc.get("unit_description"):
                svc["unit_description"] = info["Description"]
            if not svc.get("url"):
                port = exec_port(info.get("ExecStart", ""))
                if port:
                    url = await first_ok(c, port)
                    if url:
                        svc["url"] = url
                        changes.append({"c": "health", "n": svc.get("name"), "x": url})

        if json.dumps(keep, sort_keys=True) != before:
            stored["services"] = keep
            self._store(c, stored)
            if changes:
                c.db.audit("system", "services_tidy", {"changes": changes[:20]})
        return changes

    async def ollama_users(self, c: Context, services: list[dict]) -> list[str]:
        """Who used Ollama in the last 7 days, with readable names (service name, else reverse DNS)."""
        rows = await asyncio.to_thread(
            c.db.report,
            "SELECT client, COUNT(*) AS n FROM requests WHERE ts>? GROUP BY client ORDER BY n DESC",
            (time.time() - 7 * 86400,),
        )
        by_client = {(s.get("client") or s.get("name")): s.get("name") for s in services}
        by_client |= client_aliases(c)
        out = []
        for row in rows[:12]:
            cl = row["client"] or "?"
            label = by_client.get(cl) or cl
            if label == cl and IP_RE.match(cl):
                host = await host_name(cl)
                label = f"{host} ({cl})" if host else ("@local" if cl in ("127.0.0.1", "::1") else cl)
            if label not in out:  # requests from before and after the client got its name
                out.append(label)
        return out

    async def collect(self, c: Context) -> None:
        await self.tidy_if_older(c, TIDY_EVERY)
        services = rows_of(self.config(c))
        results = await self.check_all(c, services)
        if results:
            rows = [(f"svc.{r['name']}", 1.0 if r["up"] else 0.0) for r in results]
            await asyncio.to_thread(c.db.add_samples, rows)

    def router(self) -> APIRouter:
        r = APIRouter(tags=["services"])

        @r.get("/status")
        async def status(opened: bool = False, user: User = Depends(current_user), c: Context = Depends(ctx)):
            if opened and user.is_admin:  # someone opens the page: look for new services now, not in 10 minutes
                await self.tidy_if_older(c, 60)
            # Health checks fan out to every service (and the helper): share one round per 10 s between all
            # users and tabs, so a viewer reloading the page cannot multiply the load.
            cache = c.state.setdefault("svc_status_cache", {})
            lock = cache.setdefault("lock", asyncio.Lock())
            async with lock:
                rows = rows_of(self.config(c))
                version = (c.state.get("svc_generation", 0), json.dumps(rows))
                if time.time() - cache.get("at", 0) > 10 or cache.get("version") != version:
                    # The list and what was measured belong together: both come from the same moment.
                    cache["services"] = rows
                    cache["results"] = await self.check_all(c, cache["services"])
                    res = await helper_call(c.settings.helper_socket, {"op": "units"}, timeout=5)
                    cache["units"] = set(res.get("allow") or []) if res.get("ok") else None
                    cache["words"] = res.get("protected") or []
                    cache["at"], cache["version"] = time.time(), version
                services, results = cache["services"], [dict(x) for x in cache["results"]]
                units, words = cache["units"], cache["words"]
            await asyncio.to_thread(self._describe, c, services, results, units, words)
            for svc, res in zip(services, results, strict=False):
                k = known_item(svc)
                if k and k["key"] == "ollama":
                    res["used_by"] += await self.ollama_users(c, services)
            return {"services": results, "helper": units is not None}

        @r.post("/action")
        async def action(body: ActionIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
            if body.confirm.strip() != body.name:
                raise HTTPException(400, "confirm_mismatch")
            cfg = self.config(c)
            svc = next((s for s in rows_of(cfg) if s.get("name") == body.name), None)
            if svc is None:
                raise HTTPException(404, "unknown_service")
            if is_protected(svc, cfg.get("protected") or []):
                raise HTTPException(403, "service_protected")
            if svc.get("unit"):
                req = {"op": "unit", "unit": svc["unit"], "action": body.action}
            elif svc.get("catalog"):
                req = {"op": "compose", "id": svc["catalog"], "action": "up" if body.action == "start" else body.action}
            elif adopt_stack(svc):
                req = {"op": "compose", "id": adopt_stack(svc), "action": "up" if body.action == "start" else body.action}
            else:
                raise HTTPException(400, "not_manageable")
            res = await helper_call(c.settings.helper_socket, req, timeout=300)
            forget_status(c)
            c.db.audit(user.username, f"service_{body.action}", {"name": body.name, "ok": res.get("ok")})
            if not res.get("ok"):
                raise HTTPException(502, failure_text(res))
            return {"ok": True}

        @r.get("/detect")
        async def detect(_: User = Depends(require_admin), c: Context = Depends(ctx)):
            gpu = c.plugins.plugins.get("gpu") if c.plugins else None
            owners = []
            if gpu is not None:
                snap = await gpu.snapshot(c)
                owners = sorted({p["owner"] for p in snap.get("processes", []) if p.get("owner")})
            clients = [
                row["client"]
                for row in await asyncio.to_thread(
                    c.db.report, "SELECT DISTINCT client FROM requests WHERE ts>? ORDER BY client", (time.time() - 30 * 86400,)
                )
            ]
            ports = listening_ports()
            probes = await probe_known(c, ports)
            found = suggest(ports, await running_units(), owners, clients, own_ports(c), probes)
            have = rows_of(self.config(c))
            keys = all_names(s.get("name") for s in have) | {s.get("unit") for s in have if s.get("unit")}
            keys |= {s.get("url") for s in have if s.get("url")}
            fresh = [f for f in found if f["name"].lower() not in keys and (not f["unit"] or f["unit"] not in keys)
                     and (not f["url"] or f["url"] not in keys)]  # fmt: skip
            return {"found": fresh}

        @r.post("/add")
        async def add(body: AddIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
            async with setting_lock(c, "plugin.services"):
                return self._add(body, user, c)

        @r.post("/edit")
        async def edit(body: EditIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
            async with setting_lock(c, "plugin.services"):
                return self._edit(body, user, c)

        @r.post("/forget")
        async def forget(body: ForgetIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
            """Remove a service from the list only (nothing is stopped or uninstalled)."""
            async with setting_lock(c, "plugin.services"):
                return self._forget(body, user, c)

        @r.get("/dismissed")
        def dismissed(_: User = Depends(require_admin), c: Context = Depends(ctx)):
            stored = c.db.get_setting("plugin.services", {}) or {}
            # One line per service: its unit and client name are allowed again together with it.
            also = {x for others in (stored.get("dismissed_with") or {}).values() for x in others}
            return {"dismissed": [d for d in stored.get("dismissed") or [] if d not in also]}

        @r.post("/restore")
        async def restore(body: ForgetIn, user: User = Depends(require_admin), c: Context = Depends(ctx)):
            """Let discovery add a service again that was removed from the list earlier."""
            async with setting_lock(c, "plugin.services"):
                stored = c.db.get_setting("plugin.services", {}) or {}
                groups = stored.get("dismissed_with") or {}
                back = {body.name, *groups.pop(body.name, [])}
                back -= {x for others in groups.values() for x in others}  # also part of another removed service
                stored["dismissed_with"] = groups
                stored["dismissed"] = [d for d in stored.get("dismissed") or [] if d not in back]
                self._store(c, stored)
            c.db.audit(user.username, "service_restored", {"name": body.name})
            return {"ok": True}

        return r

    def _describe(self, c: Context, services: list[dict], results: list[dict], units: set[str] | None, words: list[str]) -> None:
        """Add what the database knows about each service (runs in a worker thread).
        units: what the root helper may start and stop; None when the helper does not run. words: what it protects."""
        since = time.time() - 86400
        for svc, res in zip(services, results, strict=False):
            row = c.db.report("SELECT AVG(value) AS a FROM samples WHERE series=? AND ts>?", (f"svc.{res['name']}", since))[0]
            res["uptime"] = None if row["a"] is None else round(row["a"] * 100, 1)
            client = svc.get("client") or svc.get("name")
            k0 = known_item(svc)
            if k0 and k0["key"] == "ollama":  # Ollama serves every client
                cnt = c.db.report(
                    "SELECT COUNT(*) AS n, GROUP_CONCAT(DISTINCT model) AS models FROM requests WHERE ts>?", (since,)
                )[0]
            else:
                cnt = c.db.report(
                    "SELECT COUNT(*) AS n, GROUP_CONCAT(DISTINCT model) AS models FROM requests WHERE client=? AND ts>?",
                    (client, since),
                )[0]
            res["requests_24h"] = cnt["n"]
            res["protected"] = is_protected(svc, self.config(c).get("protected") or [])
            if svc.get("unit") and (is_protected({"unit": svc["unit"]}, words) or DENY_RE.fullmatch(svc["unit"])):
                res["protected"] = True  # the root helper refuses it, whatever is on the list
            can = bool(svc.get("unit") or svc.get("catalog") or adopt_stack(svc)) and not res["protected"]
            # Buttons only for what will work. For a unit that is not on the list the page says how to add it.
            unit = svc.get("unit")
            res["not_allowed"] = unit if can and unit and units is not None and unit not in units else None
            res["manageable"] = can and units is not None and not res["not_allowed"]
            res["catalog"] = svc.get("catalog")
            ct = catalog_text(svc)
            res["purpose"] = bilingual(svc.get("purpose"), ct.get("purpose")) or auto_purpose(svc)
            if ct.get("name") and svc.get("name") == ct["name"].get("en"):
                res["label"] = ct["name"]  # shown in the UI language; "name" stays the stable key
            elif k0 and (svc.get("name") or "") in k0.get("aka", []):
                res["label"] = k0["name"]  # stored under the earlier name of this app
            res["plugin"] = svc.get("catalog") or plugin_for(svc)
            res["used_by_manual"] = svc.get("used_by") or ""
            res["used_by"] = [u for u in (svc.get("used_by") or "").split(",") if u.strip()]
            res["client"] = svc.get("client") or ""
            res["models"] = [m for m in (cnt["models"] or "").split(",") if m]

    def _add(self, body: AddIn, user: User, c: Context) -> dict:
        stored = c.db.get_setting("plugin.services", {}) or {}
        current = rows_of(stored)
        names = {(s.get("name") or "").lower() for s in current}
        added = []
        for svc in body.services:
            if svc.name.lower() in names:
                continue
            item = {"name": svc.name, "url": svc.url, "unit": svc.unit, "client": svc.client or svc.name,
                    "purpose": svc.purpose, "manual": True}  # fmt: skip
            current.append(item)
            names.add(svc.name.lower())
            added.append(svc.name)
        if not added:
            raise HTTPException(400, "nothing_to_add")
        stored["services"] = current
        self._store(c, stored)
        c.db.audit(user.username, "services_added", {"names": added})
        return {"ok": True, "added": added}

    def _edit(self, body: EditIn, user: User, c: Context) -> dict:
        stored = c.db.get_setting("plugin.services", {}) or {}
        current = rows_of(stored)
        svc = next((s for s in current if s.get("name") == body.name), None)
        if svc is None:
            raise HTTPException(404, "unknown_service")
        new = body.new_name.strip() or body.name
        if new != body.name and any(s is not svc and (s.get("name") or "").lower() == new.lower() for s in current):
            raise HTTPException(409, "name_taken")
        ip = svc.get("client") or svc.get("name") or ""
        if IP_RE.match(ip) and new != body.name and not IP_RE.match(new):
            label = re.sub(r"\s*\([^)]*\)\s*$", "", new).strip() or new
            ustored = c.db.get_setting("plugin.usage", {}) or {}
            known = ustored.get("clients")
            ustored["clients"] = {**(known if isinstance(known, dict) else {}), ip: label}
            c.db.set_setting("plugin.usage", ustored)
        svc.update(name=new, purpose=body.purpose.strip(), used_by=body.used_by.strip(),
                   client=body.client.strip() or svc.get("client") or new, edited=True)  # fmt: skip
        stored["services"] = current
        self._store(c, stored)
        c.db.audit(user.username, "service_edited", {"name": body.name, "new_name": new})
        return {"ok": True}

    def _forget(self, body: ForgetIn, user: User, c: Context) -> dict:
        stored = c.db.get_setting("plugin.services", {}) or {}
        current = rows_of(stored)
        svc = next((s for s in current if s.get("name") == body.name), None)
        if svc is None:
            raise HTTPException(404, "unknown_service")
        if svc.get("catalog"):
            raise HTTPException(400, "use_catalog_remove")
        stored["services"] = [s for s in current if s is not svc]
        words = {x for x in (svc.get("name"), svc.get("unit"), svc.get("client")) if x}
        stored["dismissed"] = sorted(set(stored.get("dismissed") or []) | words)
        stored["dismissed_with"] = {**(stored.get("dismissed_with") or {}), svc["name"]: sorted(words - {svc["name"]})}
        self._store(c, stored)
        c.db.audit(user.username, "service_forgotten", {"name": body.name})
        return {"ok": True}
