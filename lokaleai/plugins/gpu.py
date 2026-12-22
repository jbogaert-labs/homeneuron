"""GPU plugin: VRAM, load, temperature and power over time, processes on the GPU, time slots."""

from __future__ import annotations

import asyncio
import re
import shlex
import time
from pathlib import Path

from fastapi import APIRouter, Depends

from ..context import Context, Hours, User, ctx, current_user
from . import Plugin

GPU_FIELDS = "index,uuid,name,memory.used,memory.total,utilization.gpu,temperature.gpu,power.draw,power.limit"
PROC_FIELDS = "gpu_uuid,pid,process_name,used_memory"


MAX_AGE = 16  # seconds a measurement may be reused: just over the collector's interval


async def run(cmd: str, *args: str, timeout: float = 10) -> str:
    proc = await asyncio.create_subprocess_exec(
        *shlex.split(cmd), *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        raise
    if proc.returncode != 0:
        raise RuntimeError(f"exit {proc.returncode}")
    return out.decode(errors="replace")


def _num(v: str) -> float | None:
    try:
        return float(v)
    except ValueError:
        return None


def parse_gpus(text: str) -> list[dict]:
    gpus = []
    for line in text.strip().splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) < 9:
            continue
        gpus.append(
            {
                "index": int(p[0]),
                "uuid": p[1],
                "name": p[2],
                "mem_used": _num(p[3]),
                "mem_total": _num(p[4]),
                "util": _num(p[5]),
                "temp": _num(p[6]),
                "power": _num(p[7]),
                "power_limit": _num(p[8]),
            }
        )
    return gpus


def describe_pid(pid: int, labels: dict[str, str]) -> str:
    """Best-effort owner of a GPU process: label rule, systemd unit, container or command."""
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
    except OSError:
        cmd = ""
    try:
        cgroup = Path(f"/proc/{pid}/cgroup").read_text()
    except OSError:
        cgroup = ""
    for pattern, label in list((labels or {}).items())[:50]:
        try:
            # Admin-written patterns run on short, bounded inputs.
            if re.search(str(pattern)[:200], cmd[:1000]) or re.search(str(pattern)[:200], cgroup[:2000]):
                return label
        except re.error:
            continue
    m = re.search(r"/([\w@.-]+\.service)", cgroup)
    if m:
        return m.group(1)
    m = re.search(r"docker[-/]([0-9a-f]{12})", cgroup)
    if m:
        return f"container {m.group(1)}"
    # Only the program name: arguments can hold paths, tokens or other users' details.
    return Path(cmd.split(" ", 1)[0]).name[:40] if cmd else ""


async def ollama_has_models(c) -> bool:
    try:
        res = await c.http.get(f"{c.settings.ollama_url}/api/ps", timeout=3)
        return bool(res.json().get("models"))
    except Exception:  # noqa: BLE001
        return False


def current_slot(slots: list[dict], minute: int) -> dict | None:
    for s in slots or []:
        try:
            if int(s["start"]) <= minute < int(s["end"]):
                return s
        except (KeyError, TypeError, ValueError):
            continue
    return None


class GpuPlugin(Plugin):
    id = "gpu"
    version = "0.1.0"
    order = 30
    interval = 15
    name = {"en": "GPU", "nl": "GPU"}
    description = {
        "en": "VRAM, load, temperature and power per GPU over time, who is on the GPU and the time-slot plan.",
        "nl": "VRAM, belasting, temperatuur en vermogen per GPU in de tijd, wie op de GPU zit en het tijdslotplan.",
    }
    settings_schema = [
        {
            "key": "slots",
            "type": "json",
            "shape": "objects",
            "default": [],
            "label": {
                "en": 'Time slots per clock hour, e.g. [{"name":"Reports","start":0,"end":15}]',
                "nl": 'Tijdsloten per klokuur, bv. [{"name":"Verslag","start":0,"end":15}]',
            },
        },
        {
            "key": "process_labels",
            "type": "json",
            "shape": "map",
            "default": {},
            "label": {
                "en": 'Name GPU processes: {"regex": "label"} on command line or cgroup',
                "nl": 'GPU-processen benoemen: {"regex": "label"} op commandoregel of cgroup',
            },
        },
    ]
    i18n = {
        "en": {
            "no_gpu": "No GPU data (nvidia-smi not available)",
            "mem": "VRAM",
            "util": "Load",
            "temp": "Temperature",
            "power": "Power",
            "processes": "Processes on the GPU",
            "owner": "Owner",
            "slot_now": "Current time slot",
            "slot_free": "free",
            "slots": "Time-slot plan (minutes of each hour)",
            "chart_mem": "VRAM used (GB)",
            "chart_util": "GPU load (%)",
            "chart_temp": "Temperature (°C)",
            "chart_power": "Power (W)",
        },
        "nl": {
            "no_gpu": "Geen GPU-gegevens (nvidia-smi niet beschikbaar)",
            "mem": "VRAM",
            "util": "Belasting",
            "temp": "Temperatuur",
            "power": "Vermogen",
            "processes": "Processen op de GPU",
            "owner": "Eigenaar",
            "slot_now": "Huidig tijdslot",
            "slot_free": "vrij",
            "slots": "Tijdslotplan (minuten van elk uur)",
            "chart_mem": "VRAM in gebruik (GB)",
            "chart_util": "GPU-belasting (%)",
            "chart_temp": "Temperatuur (°C)",
            "chart_power": "Vermogen (W)",
        },
    }

    async def gpus(self, c: Context, max_age: float = 0) -> list[dict] | None:
        """The GPUs with their numbers; None when nvidia-smi does not work. A measurement up to max_age seconds old
        is used again (the collector takes one every 15 s, so an open page starts no extra nvidia-smi)."""
        last = c.state.get("gpu_last")
        if last and time.time() - last[0] <= max_age:
            return last[1]
        try:
            out = parse_gpus(await run(c.settings.nvidia_smi, f"--query-gpu={GPU_FIELDS}", "--format=csv,noheader,nounits"))
        except Exception:  # noqa: BLE001
            out = None
        c.state["gpu_last"] = (time.time(), out)
        return out

    async def snapshot(self, c: Context) -> dict:
        lock = c.state.setdefault("gpu_lock", asyncio.Lock())
        async with lock:  # several tabs at once share one round
            gpus = await self.gpus(c, max_age=MAX_AGE)
            if gpus is None:
                return {"available": False, "gpus": [], "processes": []}
            last = c.state.get("gpu_procs")
            if not last or time.time() - last[0] > MAX_AGE:
                last = c.state["gpu_procs"] = (time.time(), await self.processes(c, gpus))
        shown = [{k: v for k, v in g.items() if k != "uuid"} for g in gpus]
        return {"available": True, "gpus": shown, "processes": last[1]}

    async def processes(self, c: Context, gpus: list[dict]) -> list[dict]:
        cfg = self.config(c)
        procs = []
        try:
            text = await run(c.settings.nvidia_smi, f"--query-compute-apps={PROC_FIELDS}", "--format=csv,noheader,nounits")
            by_uuid = {g["uuid"]: g["index"] for g in gpus}
            for line in text.strip().splitlines():
                p = [x.strip() for x in line.split(",")]
                if len(p) < 4 or not p[1].isdigit():
                    continue
                pid = int(p[1])
                name = p[2].rsplit("/", 1)[-1]
                owner = describe_pid(pid, cfg.get("process_labels") or {})
                if not owner and name.startswith("["):
                    # nvidia-smi sees the host PID (other PID namespace, e.g. in an LXC): /proc has nothing for it.
                    owner = "ollama?" if await ollama_has_models(c) else ""
                procs.append(
                    {
                        "gpu": by_uuid.get(p[0]),
                        "pid": pid,
                        "name": name if not name.startswith("[") else None,
                        "mem": _num(p[3]),
                        "owner": owner,
                    }
                )
        except Exception:  # noqa: BLE001
            pass
        return procs

    async def collect(self, c: Context) -> None:
        rows = []
        for g in await self.gpus(c) or []:
            i = g["index"]
            for key, val in (("mem", g["mem_used"]), ("util", g["util"]), ("temp", g["temp"]), ("power", g["power"])):
                if val is not None:
                    rows.append((f"gpu.{i}.{key}", val / 1024 if key == "mem" else val))
        if rows:
            await asyncio.to_thread(c.db.add_samples, rows)

    def router(self) -> APIRouter:
        r = APIRouter(tags=["gpu"])

        @r.get("/status")
        async def status(_: User = Depends(current_user), c: Context = Depends(ctx)):
            snap = dict(await self.snapshot(c))
            slots = self.config(c).get("slots") or []
            snap["slots"] = slots
            snap["slot_now"] = current_slot(slots, time.localtime().tm_min)
            return snap

        @r.get("/history")
        def history(hours: Hours = 24, _: User = Depends(current_user), c: Context = Depends(ctx)):
            now = time.time()
            return c.db.series("gpu.", now - hours * 3600, now)

        return r
