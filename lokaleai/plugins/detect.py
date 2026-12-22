"""Read-only discovery of AI services on this machine.

Sources (all readable without root): listening TCP ports (/proc/net/tcp*), running systemd
units, processes on the GPU (nvidia-smi) and clients seen in Ollama's request log. Results are
suggestions; the admin decides what to add.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

# Known AI services, matched on port and/or unit name. Generic names only.
CATALOG: list[dict] = [
    {
        "key": "ollama",
        "name": "Ollama",
        "port": 11434,
        "path": "/api/version",
        "units": ["ollama"],
        "purpose": {"en": "Runs the local language models for all apps", "nl": "Draait de lokale taalmodellen voor alle apps"},
    },
    {
        "key": "comfyui",
        "name": "ComfyUI",
        "port": 8188,
        "path": "/system_stats",
        "units": ["comfyui", "comfy"],
        "purpose": {"en": "Image generation", "nl": "Afbeeldingen genereren"},
    },
    {
        "key": "a1111",
        "name": "Stable Diffusion WebUI",
        "port": 7861,
        "path": "/",
        "units": ["stable-diffusion"],
        "purpose": {"en": "Image generation", "nl": "Afbeeldingen genereren"},
    },
    {
        "key": "openwebui",
        "name": "Open WebUI",
        "port": 3000,
        "path": "/health",
        "units": ["open-webui"],
        "purpose": {"en": "Chat interface for the local models", "nl": "Chatinterface voor de lokale modellen"},
    },
    {
        "key": "vllm",
        "name": "vLLM / OpenAI-compatible",
        "port": 8000,
        "path": "/v1/models",
        "units": ["vllm"],
        "purpose": {"en": "OpenAI-compatible model server", "nl": "OpenAI-compatibele modelserver"},
    },
    {
        "key": "llamacpp",
        "name": "llama.cpp server",
        "port": 8080,
        "path": "/health",
        "units": ["llama-server", "llamacpp"],
        "purpose": {"en": "Model server (GGUF)", "nl": "Modelserver (GGUF)"},
    },
    {
        "key": "whisper",
        "name": "Whisper",
        "port": 9000,
        "path": "/docs",
        "units": ["whisper"],
        "purpose": {"en": "Speech to text", "nl": "Spraak naar tekst"},
    },
    {
        "key": "pentest",
        "name": "LabStrike",
        "aka": ["Pentest orchestrator", "Pentest-orchestrator"],  # names in lists of older versions
        "port": 8090,
        "path": "/",
        "text": "pentest",
        "units": ["orchestrator"],
        "purpose": {
            "en": "Pentest scheduler and dashboard (uses Ollama for analysis)",
            "nl": "Pentest-planner en dashboard (gebruikt Ollama voor analyse)",
        },
    },
    {
        "key": "aiverslag",
        "name": "LabSentry",
        "aka": ["AI-verslag", "AI report"],
        "port": None,
        "path": "/",
        "units": ["aiverslag"],
        "purpose": {"en": "Daily AI reports", "nl": "Dagelijkse AI-verslagen"},
    },
    {
        "key": "modlab",
        "name": "ModLab AI worker",
        "port": 7860,
        "path": "/health",
        "units": ["modlab"],
        "purpose": {"en": "ModLab (game modding) AI tasks", "nl": "AI-taken voor ModLab (game modding)"},
    },
]
LOCAL_CLIENT = {
    "en": "Apps on this machine that call Ollama directly",
    "nl": "Apps op deze machine die Ollama rechtstreeks aanroepen",
}
AI_UNIT_RE = re.compile(
    r"ollama|aiverslag|whisper|wispr|comfy|webui|vllm|llama|llm|esrgan|upscal|modlab|orchestrator|jarvis|tts|stt|ai[-_]", re.I
)
SKIP_PORTS = {22, 25, 53, 111, 123, 631, 4222, 10050}


def item_names(item: dict) -> set[str]:
    """Lower-case names a stored service of this product can have: the current one and earlier ones."""
    return {n.lower() for n in (item["name"], *item.get("aka", []))}


def all_names(names) -> set[str]:
    """These names in lower case, plus every other name of the products they stand for."""
    out = {str(n).lower() for n in names if n}
    return out.union(*(item_names(i) for i in CATALOG if item_names(i) & out))


def listening_ports(proc_root: str = "/proc") -> set[int]:
    ports: set[int] = set()
    for name in ("net/tcp", "net/tcp6"):
        try:
            lines = Path(proc_root, name).read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            if len(parts) > 3 and parts[3] == "0A":  # LISTEN
                ports.add(int(parts[1].rsplit(":", 1)[1], 16))
    return ports


async def running_units() -> list[str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            "systemctl", "list-units", "--type=service", "--state=running", "--no-legend", "--plain", "--no-pager",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        out, _ = await asyncio.wait_for(proc.communicate(), 8)
    except Exception:  # noqa: BLE001
        return []
    return [ln.split()[0] for ln in out.decode(errors="replace").splitlines() if ln.strip()]


def unit_matches(unit: str, keys: list[str]) -> bool:
    """Keyword must start the unit name or follow a separator: "llama" must not match "ollama"."""
    name = unit.lower().removesuffix(".service")
    return any(re.search(rf"(^|[-_.@]){re.escape(k)}($|[-_.@])", name) or name.startswith(k) for k in keys)


def suggest(
    ports: set[int],
    units: list[str],
    gpu_owners: list[str],
    clients: list[str],
    own_ports: set[int],
    probes: dict[int, bool] | None = None,
) -> list[dict]:
    """probes: port -> True if the known health path answered 2xx. Without probes, a port hit is trusted."""
    out: list[dict] = []
    used_ports: set[int] = set()
    used_units: set[str] = set()
    for item in CATALOG:
        unit = next((u for u in units if unit_matches(u, item["units"])), None)
        port_hit = bool(item["port"]) and item["port"] in ports and (probes is None or probes.get(item["port"], False))
        if not unit and not port_hit:
            continue
        svc = {"name": item["name"], "url": "", "unit": unit or "", "client": item["name"], "source": [],
               "purpose": item.get("purpose", "")}  # fmt: skip
        if port_hit:
            svc["url"] = f"http://127.0.0.1:{item['port']}{item['path']}"
            svc["source"].append(f"port {item['port']}")
            used_ports.add(item["port"])
        if unit:
            svc["source"].append(f"systemd {unit}")
            used_units.add(unit)
        out.append(svc)
    for u in units:
        if u not in used_units and AI_UNIT_RE.search(u) and not u.startswith("lokale-ai"):
            out.append({"name": u.removesuffix(".service"), "url": "", "unit": u, "client": "", "source": [f"systemd {u}"]})
    for owner in gpu_owners:
        if owner and not any(owner in (s["unit"], s["name"]) for s in out):
            out.append({"name": owner, "url": "", "unit": owner if owner.endswith(".service") else "", "client": "",
                        "source": ["GPU"]})  # fmt: skip
    for p in sorted(ports - used_ports - SKIP_PORTS - own_ports):
        if 1024 <= p < 32768:
            out.append({"name": f"Port {p}", "url": f"http://127.0.0.1:{p}/", "unit": "", "client": "",
                        "source": [f"port {p}"], "unknown": True})  # fmt: skip
    return out
