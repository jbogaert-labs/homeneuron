"""Root helper for HomeNeuron (runs as its own systemd service, stdlib only).

The web app runs unprivileged. For the few actions that need root it talks to this helper over a
unix socket (group lokaleai, mode 0660). The helper only knows a fixed set of operations:

* unit     start/stop/restart/status of a systemd unit (denylist for system-critical units)
* compose  up/stop/restart/down/ps of a stack that HomeNeuron installed itself (own folder only)
* install  copy a catalog entry (shipped with the release, never sent by the app) into the
           services folder, write its .env from declared variables only, and start it
* script   run install/update/uninstall.sh of a native catalog entry (e.g. Ollama)
* configure change the variables of an installed stack (secrets stay unless replaced) and recreate it
* uninstall stop and remove such a stack (volumes are kept unless purge is set)
* settings  the variables of an installed stack (for secrets only whether they are set)
* units     which units may be started and stopped, and the protected words
* progress  how far the running installs are (last line of output and percentage)

Every request is logged to stdout (journal).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
from pathlib import Path

# All patterns are used with fullmatch (a "$" would also accept a trailing newline).
UNIT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9@._-]{0,119}\.service")
ID_RE = re.compile(r"[a-z][a-z0-9-]{1,40}")
VALUE_RE = re.compile(r"[A-Za-z0-9._:/@,+=-]{0,200}")
SECRET_RE = re.compile(r"[A-Za-z0-9._:/@,+=~-]{0,512}")  # API keys/tokens: no spaces, quotes or newlines
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}|")
VERSION_RE = re.compile(r"v?[0-9]+(\.[0-9]+){0,3}([-+][A-Za-z0-9.]{1,40})?|")
HOSTPORT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}(:[0-9]{1,5})?|")
URL_RE = re.compile(r"https?://[A-Za-z0-9][A-Za-z0-9.-]{0,252}(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]*)?")
DENY_RE = re.compile(
    r"^(ssh|sshd|sshd@.*|systemd-.*|dbus|dbus-.*|cron|crond|anacron|networking|network.*|NetworkManager.*|wpa_supplicant.*|"
    r"docker|containerd|podman.*|lxc.*|lxcfs|pve.*|qemu-.*|libvirt.*|corosync|ceph.*|zfs.*|nfs.*|smbd|nmbd|rpcbind|iscsid|"
    r"lokale-ai.*|ufw|nftables|iptables|ip6tables|netfilter-persistent|firewalld|fail2ban|crowdsec.*|apparmor|auditd|"
    r"tailscaled|wg-quick@.*|openvpn.*|zerotier-one|cloudflared.*|chrony|chronyd|ntp|ntpd|systemd-timesyncd|"
    r"getty.*|serial-getty.*|user@.*|polkit|rsyslog|journald|emergency|rescue|unattended-upgrades|apt-daily.*|"
    r"halt|poweroff|reboot|kexec|shutdown)\.service$"
)
# Allow-list (root-owned file, one unit per line), written by the installer. Without it only the units of the
# shipped catalog are allowed: the helper fails closed.
UNIT_ALLOW_FILE = os.environ.get("LAI_HELPER_UNIT_ALLOW", "/etc/lokale-ai/units.allow")
# Services that are never started, stopped or restarted from the app (root-owned file, one name part per line,
# matched case-insensitively against the unit name). The installer writes it; without the file this list applies.
PROTECTED_FILE = os.environ.get("LAI_HELPER_PROTECTED", "/etc/lokale-ai/protected")
PROTECTED_FALLBACK = ("pentest", "orchestrator", "aiverslag", "ai-verslag")
UNIT_ACTIONS = {"start", "stop", "restart", "status"}
MAX_REPLY = 1024 * 1024  # longest answer on the socket
COMPOSE_ACTIONS = {"up", "stop", "restart", "down", "ps", "pull"}


class Config:
    def __init__(self) -> None:
        self.socket = os.environ.get("LAI_HELPER_SOCKET", "/run/lokale-ai-helper/helper.sock")
        self.group = os.environ.get("LAI_HELPER_GROUP", "lokaleai")
        # The catalog ships inside the installed package, next to this file (never sent by the app).
        self.catalog = Path(os.environ.get("LAI_CATALOG_DIR", str(Path(__file__).resolve().parent / "catalog")))
        self.services = Path(os.environ.get("LAI_SERVICES_DIR", "/var/lib/lokale-ai-services"))
        self.systemctl = os.environ.get("LAI_HELPER_SYSTEMCTL", "systemctl")
        self.docker = os.environ.get("LAI_HELPER_DOCKER", "docker")
        self.unit_allow = Path(os.environ.get("LAI_HELPER_UNIT_ALLOW", UNIT_ALLOW_FILE))
        self.protected_file = Path(os.environ.get("LAI_HELPER_PROTECTED", PROTECTED_FILE))
        group = os.environ.get("LAI_HELPER_GROUP", "lokaleai")
        # Who may talk to the socket: root, the helper's own user (tests) and the members of the group.
        self.allowed_uids = {0, os.geteuid()}
        try:
            import grp
            import pwd

            gr = grp.getgrnam(group)
            self.allowed_gids = {gr.gr_gid}
            self.allowed_uids |= {pwd.getpwnam(u).pw_uid for u in gr.gr_mem if _user_exists(u)}
            self.allowed_uids |= {p.pw_uid for p in pwd.getpwall() if p.pw_gid == gr.gr_gid}
        except (KeyError, ImportError):
            self.allowed_gids = set()


def _user_exists(name: str) -> bool:
    try:
        import pwd

        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


def _lines(path: Path) -> set[str]:
    try:
        return {ln.strip() for ln in path.read_text().splitlines() if ln.strip() and not ln.lstrip().startswith("#")}
    except OSError:
        return set()


def catalog_units(cfg: Config) -> set[str]:
    """systemd units of the shipped native catalog entries (e.g. ollama.service)."""
    out = set()
    for d in cfg.catalog.iterdir() if cfg.catalog.is_dir() else []:
        m = _manifest(cfg, d.name)
        if m.get("kind") == "native":
            out |= {u for u in (m.get("detect") or {}).get("units") or [] if isinstance(u, str)}
    return out


def unit_allowed(cfg: Config, unit: str) -> bool:
    if not UNIT_RE.fullmatch(unit) or DENY_RE.fullmatch(unit):
        return False
    return unit in _lines(cfg.unit_allow) | catalog_units(cfg)


def unit_protected(cfg: Config, unit: str) -> bool:
    words = {w.lower() for w in _lines(cfg.protected_file)} if cfg.protected_file.is_file() else PROTECTED_FALLBACK
    return any(w and w in unit.lower() for w in words)


def _run(cmd: list[str], timeout: int = 120, cwd: Path | None = None, keep: int = 4000) -> dict:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        return {"ok": p.returncode == 0, "code": p.returncode, "out": (p.stdout + p.stderr)[-keep:]}
    except subprocess.TimeoutExpired:
        return {"ok": False, "code": -1, "out": "timeout"}
    except OSError as exc:
        return {"ok": False, "code": -1, "out": str(exc)}


# What the running installs print last, per catalog id: {"pct": 0-100 or None, "line": text}.
JOBS: dict[str, dict] = {}
_PCT_RE = re.compile(r"(\d{1,3})(?:\.\d+)?%")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _note_progress(sid: str, line: str) -> None:
    line = _ANSI_RE.sub("", line).strip()
    pct = _PCT_RE.findall(line)
    job = JOBS.setdefault(sid, {"pct": None, "line": ""})
    if pct:
        job["pct"] = min(int(pct[-1]), 100)
    if words := re.sub(r"[#=\s]*\d{1,3}(?:\.\d+)?%", "", line).strip(" #=-"):  # a new step, not just the bar moving
        job["line"] = words.removeprefix(">>> ")[:200]
        if not pct:
            job["pct"] = None


def _run_live(sid: str, cmd: list[str], timeout: int, cwd: Path | None = None, env: dict | None = None) -> dict:
    """Like _run, but keeps track of the output while it comes in (a progress bar ends its lines with a carriage return)."""
    JOBS[sid] = {"pct": None, "line": ""}
    out = bytearray()
    try:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, cwd=cwd, env=env)
    except OSError as exc:
        JOBS.pop(sid, None)
        return {"ok": False, "code": -1, "out": str(exc)}
    expired = threading.Event()

    def stop() -> None:
        expired.set()
        p.kill()

    timer = threading.Timer(timeout, stop)
    timer.start()
    try:
        rest = b""
        while chunk := p.stdout.read1(4096):
            *lines, rest = re.split(rb"[\r\n]+", rest + chunk)
            for ln in lines:
                _note_progress(sid, ln.decode(errors="replace"))
            out += chunk
            del out[:-65536]
        code = p.wait()
    finally:
        timer.cancel()
        p.stdout.close()
        JOBS.pop(sid, None)
    if expired.is_set():
        return {"ok": False, "code": -1, "out": "timeout"}
    # Only the last state of a progress bar: \r went back to the start of the line.
    text = "\n".join(ln.rstrip("\r").rsplit("\r", 1)[-1] for ln in out.decode(errors="replace").split("\n"))
    return {"ok": code == 0, "code": code, "out": text[-4000:]}


def _compose(cfg: Config, sid: str, *args: str, timeout: int = 600) -> dict:
    d = cfg.services / sid
    cmd = [cfg.docker, "compose", "-p", f"lai-{sid}", "-f", str(d / "compose.yml"), "--env-file", str(d / ".env"), *args]
    if args[0] in ("up", "pull"):  # these can download
        return _run_live(sid, cmd, timeout, cwd=d)
    # The state of a stack is one JSON line per container: cut short, it cannot be read.
    return _run(cmd, timeout=timeout, cwd=d, keep=MAX_REPLY // 4 if args[0] == "ps" else 4000)


def _docker_missing(cfg: Config) -> str | None:
    """Error code when containers cannot run here: no docker, or docker without its Compose plugin."""
    if _run([cfg.docker, "compose", "version"], timeout=30)["ok"]:
        return None
    return "compose_missing" if shutil.which(cfg.docker) else "docker_missing"


def _has_volumes(cfg: Config, sid: str) -> bool:
    """Whether Docker volumes of this stack exist (e.g. kept by an earlier removal). True when that is unknown."""
    label = f"label=com.docker.compose.project=lai-{sid}"
    res = _run([cfg.docker, "volume", "ls", "-q", "--filter", label], timeout=30)
    return not res["ok"] or bool(res["out"].strip())


COMPOSE_FILES = ("compose.yml", "compose.yaml", "docker-compose.yml", "docker-compose.yaml")


def _manifest(cfg: Config, sid: str) -> dict:
    try:
        return json.loads((cfg.catalog / sid / "manifest.json").read_text())
    except (OSError, ValueError):
        return {}


def _num(val: str) -> bool:
    """Plain ASCII digits only (str.isdigit also accepts other scripts and superscripts)."""
    return bool(re.fullmatch(r"[0-9]{1,9}", val))


def value_ok(var: dict, val: str, port_var: str | None = None) -> bool:
    """Check a value against the type its manifest declares (the web app checks too, but this is the boundary)."""
    if var.get("secret"):
        return bool(SECRET_RE.fullmatch(val))
    kind = "port" if port_var and var.get("key") == port_var else var.get("type", "name")
    if kind == "port":
        return _num(val) and 1 <= int(val) <= 65535
    if kind == "int":
        lo, hi = int(var.get("min", 0)), int(var.get("max", 1_000_000))
        return _num(val) and lo <= int(val) <= hi
    if kind == "version":
        return bool(VERSION_RE.fullmatch(val))
    if kind == "hostport":
        return bool(HOSTPORT_RE.fullmatch(val)) and all(_num(p) and int(p) <= 65535 for p in val.split(":")[1:])
    if kind == "ip":
        parts = val.split(".")
        return len(parts) == 4 and all(_num(x) and int(x) <= 255 and str(int(x)) == x for x in parts)
    if kind == "url":
        return bool(URL_RE.fullmatch(val)) and ".." not in val
    if kind == "dir":
        roots = [r.rstrip("/") for r in var.get("roots") or []]
        return (
            bool(VALUE_RE.fullmatch(val))
            and val.startswith("/")
            and os.path.normpath(val) == val.rstrip("/")
            and any(val == r or val.startswith(r + "/") for r in roots)
        )
    return bool(NAME_RE.fullmatch(val))


def _build_env(manifest: dict, env_in: dict, old: dict[str, str], installed: bool = False) -> tuple[dict[str, str], str | None]:
    """Only declared variables, each checked against its declared type. Secrets: an empty value keeps the old one.
    "unset" in the manifest is what an installation from before the variable existed does: it keeps doing that."""
    env: dict[str, str] = {}
    for var in manifest.get("env", []):
        key = var["key"]
        secret = bool(var.get("secret"))
        if key in env_in:
            val = str(env_in[key])
            if secret and val == "" and key in old:
                val = old[key]
        else:
            default = var.get("unset", var.get("default", "")) if installed else var.get("default", "")
            val = old.get(key, str(default))
        if not value_ok(var, val, manifest.get("port_var")):
            return {}, f"bad_value:{key}"
        env[key] = val
    return env, None


def _read_env(path: Path) -> dict[str, str]:
    out = {}
    try:
        for line in path.read_text().splitlines():
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                out[k] = v
    except OSError:
        pass
    return out


def _write_env(path: Path, env: dict[str, str]) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("".join(f"{k}={v}\n" for k, v in env.items()))
    os.chmod(path, 0o600)


def handle(cfg: Config, req: dict) -> dict:
    op = req.get("op")
    if op == "ping":
        return {"ok": True}
    if op == "unit":
        unit, action = str(req.get("unit", "")), req.get("action")
        if not unit_allowed(cfg, unit) or action not in UNIT_ACTIONS:
            return {"ok": False, "error": "refused"}
        if action == "status":
            return _run([cfg.systemctl, "is-active", "--", unit], timeout=10) | {"ok": True}
        if unit_protected(cfg, unit):
            return {"ok": False, "error": "protected"}
        return _run([cfg.systemctl, action, "--", unit], timeout=120)
    if op == "units":
        words = _lines(cfg.protected_file) if cfg.protected_file.is_file() else set(PROTECTED_FALLBACK)
        return {"ok": True, "allow": sorted(_lines(cfg.unit_allow) | catalog_units(cfg)), "protected": sorted(words)}
    if op == "progress":
        return {"ok": True, "jobs": {sid: dict(job) for sid, job in list(JOBS.items())}}
    if op == "installed":
        # Stacks HomeNeuron installed (folders with a compose.yml), so the app can find back a lost install.
        names = sorted(d.name for d in cfg.services.iterdir() if ID_RE.fullmatch(d.name) and (d / "compose.yml").exists())
        return {"ok": True, "ids": names}
    sid = str(req.get("id", ""))
    if not ID_RE.fullmatch(sid):
        return {"ok": False, "error": "bad_id"}
    if op == "settings":
        if not (cfg.services / sid / "compose.yml").exists():
            return {"ok": False, "error": "not_installed"}
        have = _read_env(cfg.services / sid / ".env")
        env = {v["key"]: bool(have[v["key"]]) if v.get("secret") else have[v["key"]]
               for v in _manifest(cfg, sid).get("env", []) if v["key"] in have}  # fmt: skip
        return {"ok": True, "env": env}
    if op == "update":
        # Newer images for an installed stack: pull, then recreate.
        if not (cfg.services / sid / "compose.yml").exists():
            return {"ok": False, "error": "not_installed"}
        res = _compose(cfg, sid, "pull", timeout=1800)
        if not res["ok"]:
            return res
        up = _compose(cfg, sid, "up", "-d", timeout=1800)
        up["out"] = (res.get("out", "") + "\n" + up.get("out", ""))[-4000:]
        return up
    if op == "compose":
        action = req.get("action")
        args = {"up": ["up", "-d"], "ps": ["ps", "--format", "json"]}.get(action, [action])
        if action in COMPOSE_ACTIONS and (cfg.services / sid / "compose.yml").exists():
            return _compose(cfg, sid, *args)
        # An existing stack that the shipped manifest declares (adopted, not installed by us):
        # only start/stop/restart/ps, never down or pull.
        m = _manifest(cfg, sid)
        adopt = m.get("adopt") or {}
        d = Path(adopt.get("compose_dir") or "/nonexistent")
        if m.get("protected") and action != "ps":
            return {"ok": False, "error": "protected"}
        if action in {"up", "stop", "restart", "ps"} and d.is_absolute() and any((d / f).exists() for f in COMPOSE_FILES):
            return _run([cfg.docker, "compose", *args], timeout=600, cwd=d, keep=MAX_REPLY // 4 if action == "ps" else 4000)
        return {"ok": False, "error": "refused"}
    if op == "script":
        # Native install/update/uninstall with a script shipped in the catalog (e.g. Ollama).
        action = req.get("action")
        m = _manifest(cfg, sid)
        script = cfg.catalog / sid / f"{action}.sh"
        if m.get("kind") != "native" or action not in {"install", "update", "uninstall"} or not script.exists():
            return {"ok": False, "error": "refused"}
        env, err = _build_env(m, req.get("env") or {}, {})
        if err:
            return {"ok": False, "error": err}
        run_env = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", **env}
        return _run_live(sid, ["/bin/sh", str(script)], 1800, cwd=script.parent, env=run_env)
    if op == "install":
        src = cfg.catalog / sid
        if not (src / "manifest.json").exists() or not (src / "compose.yml").exists():
            return {"ok": False, "error": "not_in_catalog"}
        if _manifest(cfg, sid).get("kind", "compose") != "compose":
            return {"ok": False, "error": "not_compose"}
        dst = cfg.services / sid
        if dst.exists():
            return {"ok": False, "error": "already_installed"}
        manifest = json.loads((src / "manifest.json").read_text())
        env, err = _build_env(manifest, req.get("env") or {}, {})
        if err:
            return {"ok": False, "error": err}
        if err := _docker_missing(cfg):
            return {"ok": False, "error": err}
        kept = _has_volumes(cfg, sid)
        dst.mkdir(parents=True, mode=0o750)
        shutil.copy2(src / "compose.yml", dst / "compose.yml")
        _write_env(dst / ".env", env)
        res = _compose(cfg, sid, "up", "-d", timeout=1800)
        if not res["ok"]:
            # Volumes that were there before (data kept by an earlier removal) stay.
            _compose(cfg, sid, "down", *([] if kept else ["-v"]), timeout=300)
            shutil.rmtree(dst, ignore_errors=True)
        return res
    if op == "configure":
        dst = cfg.services / sid
        src = cfg.catalog / sid
        if not (dst / "compose.yml").exists() or not (src / "manifest.json").exists():
            return {"ok": False, "error": "not_installed"}
        manifest = json.loads((src / "manifest.json").read_text())
        old = _read_env(dst / ".env")
        env, err = _build_env(manifest, req.get("env") or {}, old, installed=True)
        if err:
            return {"ok": False, "error": err}
        shutil.copy2(dst / ".env", dst / ".env.bak")
        shutil.copy2(dst / "compose.yml", dst / "compose.yml.bak")
        shutil.copy2(src / "compose.yml", dst / "compose.yml")  # also picks up catalog updates
        _write_env(dst / ".env", env)
        res = _compose(cfg, sid, "up", "-d", timeout=1800)
        if not res["ok"]:
            # Roll back both files, so the stack comes back exactly as it was.
            shutil.copy2(dst / ".env.bak", dst / ".env")
            shutil.copy2(dst / "compose.yml.bak", dst / "compose.yml")
            _compose(cfg, sid, "up", "-d", timeout=600)
        return res
    if op == "uninstall":
        dst = cfg.services / sid
        if not (dst / "compose.yml").exists():
            return {"ok": False, "error": "not_installed"}
        args = ["down", "-v"] if req.get("purge") else ["down"]
        res = _compose(cfg, sid, *args, timeout=300)
        if res["ok"]:
            shutil.rmtree(dst, ignore_errors=True)
        return res
    return {"ok": False, "error": "unknown_op"}


def _peer_ok(cfg: Config, sock: socket.socket) -> bool:
    """Only root, the helper's own user and members of the lokaleai group (the web app) may ask anything."""
    try:
        import struct

        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, gid = struct.unpack("3i", creds)
    except (OSError, AttributeError):
        return True  # no SO_PEERCRED on this platform: the socket's 0660 mode still applies
    return uid in cfg.allowed_uids or gid in cfg.allowed_gids


def make_server(cfg: Config) -> socketserver.UnixStreamServer:
    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            if not _peer_ok(cfg, self.request):
                print(json.dumps({"req": "refused peer"}), flush=True)
                self.wfile.write(b'{"ok": false, "error": "refused"}\n')
                return
            req = None
            try:
                req = json.loads(self.rfile.readline(65536) or b"{}")
                res = handle(cfg, req) if isinstance(req, dict) else {"ok": False, "error": "bad_request"}
            except Exception as exc:  # noqa: BLE001
                res = {"ok": False, "error": type(exc).__name__}
            safe = {k: req.get(k) for k in ("op", "action", "unit", "id")} if isinstance(req, dict) else {}
            if safe.get("op") != "progress":  # asked every few seconds during an install
                print(json.dumps({"req": safe, "ok": res.get("ok"), "error": res.get("error")}), flush=True)
            self.wfile.write(json.dumps(res).encode() + b"\n")

    path = Path(cfg.socket)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    server = socketserver.ThreadingUnixStreamServer(str(path), Handler)
    os.chmod(path, 0o660)
    if os.geteuid() == 0:
        import grp

        try:
            os.chown(path, 0, grp.getgrnam(cfg.group).gr_gid)
        except KeyError:
            pass
    return server


def main() -> None:
    cfg = Config()
    cfg.services.mkdir(parents=True, exist_ok=True, mode=0o750)
    server = make_server(cfg)
    print(f"lokale-ai-helper listening on {cfg.socket}", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()


def failure_text(res: dict) -> str:
    """Readable reason for a failed helper job: the error code, else the lines that say what went wrong
    (an installer's last progress line such as ">>> Installing ..." alone looks like it is still busy)."""
    if res.get("error"):
        return str(res["error"])
    lines = [ln.strip() for ln in (res.get("out") or "").splitlines() if ln.strip()]
    bad = [ln for ln in lines if any(w in ln.lower() for w in ("error", "failed", "fatal", "not found", "denied", "requires"))]
    pick = bad[-3:] or lines[-3:]
    code = res.get("code")
    # "failed:<detail>": the UI shows "Failed"/"Mislukt" in its language, then the tool output as it is.
    parts = ([f"exit {code}"] if code not in (None, 0) else []) + pick
    return ("failed:" + " | ".join(parts))[:400] if parts else "failed"


async def call(socket_path: str, req: dict, timeout: float = 1900) -> dict:
    """Client side, used by the web app."""
    import asyncio

    try:
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(socket_path, limit=MAX_REPLY), 5)
    except (TimeoutError, OSError):
        return {"ok": False, "error": "helper_unavailable"}
    try:
        writer.write(json.dumps(req).encode() + b"\n")
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout)
        return json.loads(line or b"{}")
    except (TimeoutError, OSError, ValueError):
        return {"ok": False, "error": "helper_error"}
    finally:
        writer.close()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--check":
        s = socket.socket(socket.AF_UNIX)
        s.connect(Config().socket)
        s.sendall(b'{"op":"ping"}\n')
        print(s.recv(100).decode().strip())
    else:
        main()
