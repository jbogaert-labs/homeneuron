"""Root helper + service actions + catalog, with fake systemctl/docker."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from lokaleai import helper
from lokaleai.plugins.catalog import load_catalog
from lokaleai.plugins.services import compose_state, is_protected


def calls(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def test_catalog_manifests_valid():
    cat = load_catalog()
    assert {"open-webui", "whisper-asr", "wyoming-whisper", "wyoming-piper"} <= set(cat)
    assert "llm-api" not in cat
    assert {"ollama", "modlab-ai-worker", "aiverslag", "pentest-orchestrator"} <= set(cat)
    for cid, m in cat.items():
        assert m["id"] == cid and m["name"]["nl"] and m["name"]["en"] and m["description"]["nl"]
        keys = {v["key"] for v in m["env"]}
        kind = m.get("kind", "compose")
        d = helper.Config().catalog / cid
        if kind == "compose":
            assert m["port_var"] in keys
            compose = (d / "compose.yml").read_text()
            for k in keys:
                assert "${" + k in compose, (cid, k)
        elif kind == "native":
            assert all((d / f"{a}.sh").exists() for a in ("install", "update", "uninstall"))
        else:
            assert kind == "adopt" and m["detect"]


def test_helper_native_and_adopt(helper_env, tmp_path, monkeypatch):
    cfg, log = helper_env
    # Native: runs the shipped script with only the declared variables (here with a fake catalog).
    cat = tmp_path / "cat"
    (cat / "tool").mkdir(parents=True)
    (cat / "tool" / "manifest.json").write_text('{"id":"tool","kind":"native","env":[{"key":"V","default":"1"}],"adopt":{}}')
    (cat / "tool" / "install.sh").write_text('echo "installed V=$V X=${X:-none}"\n')
    cfg.catalog = cat
    res = helper.handle(cfg, {"op": "script", "id": "tool", "action": "install", "env": {"V": "2", "X": "evil"}})
    assert res["ok"] and "installed V=2 X=none" in res["out"]
    assert helper.handle(cfg, {"op": "script", "id": "tool", "action": "uninstall"})["error"] == "refused"  # no script
    assert helper.handle(cfg, {"op": "install", "id": "tool"})["error"] == "not_in_catalog"
    # Adopt: start/stop an existing compose dir declared in the manifest, never down.
    stack = tmp_path / "stack"
    stack.mkdir()
    (stack / "docker-compose.yml").write_text("services: {}\n")
    (cat / "worker").mkdir()
    (cat / "worker" / "manifest.json").write_text(
        json.dumps({"id": "worker", "kind": "adopt", "adopt": {"compose_dir": str(stack)}})
    )
    assert helper.handle(cfg, {"op": "compose", "id": "worker", "action": "restart"})["ok"]
    assert calls(log)[-1].endswith("compose restart")
    assert helper.handle(cfg, {"op": "compose", "id": "worker", "action": "down"})["error"] == "refused"
    assert helper.handle(cfg, {"op": "compose", "id": "worker", "action": "pull"})["error"] == "refused"


def test_helper_unit_ops(helper_env):
    cfg, log = helper_env
    assert helper.handle(cfg, {"op": "ping"})["ok"]
    assert helper.handle(cfg, {"op": "unit", "unit": "comfyui.service", "action": "restart"})["ok"]
    assert calls(log)[-1].endswith("systemctl restart -- comfyui.service")
    # Protected services are refused by the helper itself, not only by the web app.
    r = helper.handle(cfg, {"op": "unit", "unit": "pentest-orchestrator.service", "action": "stop"})
    assert r == {"ok": False, "error": "protected"}
    assert helper.handle(cfg, {"op": "unit", "unit": "pentest-orchestrator.service", "action": "status"})["ok"]
    (cfg.protected_file).write_text("comfy\n")
    assert helper.handle(cfg, {"op": "unit", "unit": "comfyui.service", "action": "restart"})["error"] == "protected"
    cfg.protected_file.unlink()
    # Option-like or newline-terminated names never pass.
    for unit in ("--force.service", "comfyui.service\n"):
        assert helper.handle(cfg, {"op": "unit", "unit": unit, "action": "stop"})["error"] == "refused"
    for unit in ("sshd.service", "docker.service", "lokale-ai.service", "pve-cluster.service", "x;rm -rf /.service", "foo"):
        assert helper.handle(cfg, {"op": "unit", "unit": unit, "action": "stop"}) == {"ok": False, "error": "refused"}
    assert helper.handle(cfg, {"op": "unit", "unit": "comfyui.service", "action": "mask"})["error"] == "refused"
    assert helper.handle(cfg, {"op": "nope", "id": "abc"})["error"] == "unknown_op"


def test_helper_install_compose_uninstall(helper_env):
    cfg, log = helper_env
    assert helper.handle(cfg, {"op": "install", "id": "not-there"})["error"] == "not_in_catalog"
    assert helper.handle(cfg, {"op": "install", "id": "../etc"})["error"] == "bad_id"
    bad = helper.handle(cfg, {"op": "install", "id": "wyoming-piper", "env": {"PORT": "1;reboot"}})
    assert bad["error"].startswith("bad_value") and not (cfg.services / "wyoming-piper").exists()
    res = helper.handle(cfg, {"op": "install", "id": "wyoming-piper", "env": {"PORT": "10222", "EVIL": "x"}})
    assert res["ok"]
    env = (cfg.services / "wyoming-piper" / ".env").read_text()
    assert "PORT=10222" in env and "EVIL" not in env
    assert "-p lai-wyoming-piper" in calls(log)[-1] and calls(log)[-1].endswith("up -d")
    assert helper.handle(cfg, {"op": "install", "id": "wyoming-piper"})["error"] == "already_installed"
    assert helper.handle(cfg, {"op": "compose", "id": "wyoming-piper", "action": "restart"})["ok"]
    assert helper.handle(cfg, {"op": "compose", "id": "wyoming-piper", "action": "exec"})["error"] == "refused"
    assert helper.handle(cfg, {"op": "compose", "id": "other", "action": "stop"})["error"] == "refused"
    assert helper.handle(cfg, {"op": "uninstall", "id": "wyoming-piper", "purge": True})["ok"]
    assert calls(log)[-1].endswith("down -v") and not (cfg.services / "wyoming-piper").exists()


def test_helper_install_failure_cleans_up(helper_env, monkeypatch):
    cfg, log = helper_env
    monkeypatch.setenv("FAIL", "1")
    assert not helper.handle(cfg, {"op": "install", "id": "whisper-asr"})["ok"]
    assert not (cfg.services / "whisper-asr").exists()


def test_helper_socket_roundtrip(helper_env):
    import asyncio

    cfg, _ = helper_env
    assert asyncio.run(helper.call(cfg.socket, {"op": "ping"}, timeout=5)) == {"ok": True}
    assert asyncio.run(helper.call("/tmp/does-not-exist.sock", {"op": "ping"}, timeout=1))["error"] == "helper_unavailable"


def test_compose_state():
    assert compose_state('[{"State":"running"}]') == "active"
    assert compose_state('{"State":"running"}\n{"State":"exited"}') == "inactive"
    assert compose_state("") == "inactive"


def test_is_protected():
    prot = ["pentest", "orchestrator", "ai-verslag", "aiverslag"]
    assert is_protected({"name": "Pentest orchestrator"}, prot)
    assert is_protected({"name": "LabStrike"}, prot) and is_protected({"name": "LabSentry"}, prot)
    assert is_protected({"name": "AI-verslag"}, ["labsentry"]) and not is_protected({"name": "Ollama"}, prot)
    assert is_protected({"name": "Mijn verslag", "unit": "aiverslag-worker.service"}, prot)
    assert not is_protected({"name": "ComfyUI", "unit": "comfyui.service"}, prot)


def test_service_actions_and_catalog(admin, helper_env):
    cfg, log = helper_env
    admin.ctx.settings.helper_socket = cfg.socket
    admin.post(
        "/api/plugins/services/config",
        json={
            "services": [
                {"name": "ComfyUI", "url": "http://127.0.0.1:9/", "unit": "comfyui.service"},
                {"name": "Pentest orchestrator", "url": "http://127.0.0.1:9/"},
                {"name": "Alleen URL", "url": "http://127.0.0.1:9/"},
            ],
            "protected": ["pentest"],
        },
    )
    s = {x["name"]: x for x in admin.get("/api/p/services/status").json()["services"]}
    assert s["ComfyUI"]["manageable"] and not s["ComfyUI"]["protected"]
    assert s["Pentest orchestrator"]["label"] == "LabStrike"  # stored under the earlier name
    assert s["Pentest orchestrator"]["protected"] and not s["Pentest orchestrator"]["manageable"]
    assert not s["Alleen URL"]["manageable"]

    act = lambda name, confirm=None: admin.post(  # noqa: E731
        "/api/p/services/action", json={"name": name, "action": "restart", "confirm": confirm or name}
    )
    assert act("ComfyUI", "comfy").status_code == 400
    assert act("Pentest orchestrator").status_code == 403
    assert act("Alleen URL").status_code == 400
    assert act("Onbekend").status_code == 404
    assert act("ComfyUI").status_code == 200
    assert calls(log)[-1].endswith("restart -- comfyui.service")

    lst = admin.get("/api/p/catalog/list").json()
    assert lst["helper"] and any(i["id"] == "wyoming-piper" for i in lst["items"])
    assert admin.post("/api/p/catalog/install", json={"id": "wyoming-piper", "env": {"PORT": "a b"}}).status_code == 400
    assert admin.post("/api/p/catalog/install", json={"id": "wyoming-piper", "env": {"PORT": "10333"}}).status_code == 200
    for _ in range(100):
        job = next(i for i in admin.get("/api/p/catalog/list").json()["items"] if i["id"] == "wyoming-piper")["job"]
        if job["status"] != "running":
            break
        time.sleep(0.05)
    assert job["status"] == "done", job
    svc = next(x for x in admin.get("/api/plugins").json()["plugins"] if x["id"] == "services")["config"]["services"]
    piper = next(x for x in svc if x.get("catalog") == "wyoming-piper")
    assert json.dumps(piper) and piper["catalog"] == "wyoming-piper"
    s = {x["name"]: x for x in admin.get("/api/p/services/status").json()["services"]}
    assert s[piper["name"]]["manageable"]
    body = {"name": piper["name"], "action": "stop", "confirm": piper["name"]}
    assert admin.post("/api/p/services/action", json=body).status_code == 200
    assert calls(log)[-1].endswith(" stop")

    assert admin.post("/api/p/catalog/remove", json={"id": "wyoming-piper", "confirm": "nee"}).status_code == 400
    assert admin.post("/api/p/catalog/remove", json={"id": "wyoming-piper", "confirm": "wyoming-piper"}).status_code == 200
    assert not (cfg.services / "wyoming-piper").exists()
    svc = next(x for x in admin.get("/api/plugins").json()["plugins"] if x["id"] == "services")["config"]["services"]
    assert not any(x.get("catalog") for x in svc)
    assert os.path.exists(cfg.socket)


def test_helper_configure_keeps_secret(helper_env):
    cfg, log = helper_env
    res = helper.handle(cfg, {"op": "install", "id": "open-webui", "env": {"OPENAI_API_KEY": "sk-abc_123"}})
    assert res["ok"]
    envf = cfg.services / "open-webui" / ".env"
    assert oct(envf.stat().st_mode & 0o777) == "0o600" and "OPENAI_API_KEY=sk-abc_123" in envf.read_text()
    assert helper.handle(cfg, {"op": "configure", "id": "open-webui", "env": {"PORT": "3090", "OPENAI_API_KEY": ""}})["ok"]
    text = envf.read_text()
    assert "PORT=3090" in text and "OPENAI_API_KEY=sk-abc_123" in text
    bad = helper.handle(cfg, {"op": "configure", "id": "open-webui", "env": {"OPENAI_API_KEY": "a b"}})
    assert bad["error"].startswith("bad_value") and "sk-abc_123" in envf.read_text()
    assert helper.handle(cfg, {"op": "configure", "id": "whisper-asr", "env": {}})["error"] == "not_installed"


def test_catalog_secret_never_returned(admin, helper_env):
    cfg, _ = helper_env
    admin.ctx.settings.helper_socket = cfg.socket
    body = {"id": "open-webui", "env": {"OPENAI_API_KEY": "sk-geheim-42"}}
    assert admin.post("/api/p/catalog/install", json=body).status_code == 200
    for _ in range(100):
        item = next(i for i in admin.get("/api/p/catalog/list").json()["items"] if i["id"] == "open-webui")
        if item["job"]["status"] != "running":
            break
        time.sleep(0.05)
    assert item["installed"], item["job"]
    assert item["installed"]["env"]["OPENAI_API_KEY"] is True
    assert admin.post("/api/p/catalog/configure", json={"id": "open-webui", "env": {"PORT": "3091"}}).status_code == 200
    assert "sk-geheim-42" in (cfg.services / "open-webui" / ".env").read_text()
    everything = admin.get("/api/p/catalog/list").text + admin.get("/api/plugins").text + admin.get("/api/audit").text
    assert "sk-geheim-42" not in everything
    item = next(i for i in admin.get("/api/p/catalog/list").json()["items"] if i["id"] == "open-webui")
    assert item["installed"]["env"]["PORT"] == "3091" and item["installed"]["env"]["OPENAI_API_KEY"] is True
    svc = next(x for x in admin.get("/api/plugins").json()["plugins"] if x["id"] == "services")["config"]["services"]
    assert any(s["url"] == "http://127.0.0.1:3091/health" for s in svc)


def test_failure_text_prefers_error_lines():
    from lokaleai.helper import failure_text

    out = ">>> Downloading ollama\nERROR: This version requires zstd for extraction\n>>> Installing ollama to /usr/local\n"
    t = failure_text({"ok": False, "code": 1, "out": out})
    assert "requires zstd" in t and "exit 1" in t and "Installing ollama" not in t
    assert failure_text({"ok": False, "error": "helper_unavailable"}) == "helper_unavailable"
    assert failure_text({"ok": False, "code": 2, "out": "a\nb"}) == "failed:exit 2 | a | b"
    assert failure_text({"ok": False, "code": 0, "out": ""}) == "failed"  # code form: the UI translates "failed"


def test_helper_update_installed_and_rollback(helper_env, monkeypatch):
    cfg, log = helper_env
    assert helper.handle(cfg, {"op": "install", "id": "wyoming-piper", "env": {"PORT": "10223"}})["ok"]
    assert helper.handle(cfg, {"op": "installed"}) == {"ok": True, "ids": ["wyoming-piper"]}
    assert helper.handle(cfg, {"op": "update", "id": "wyoming-piper"})["ok"]
    assert calls(log)[-2].endswith(" pull") and calls(log)[-1].endswith("up -d")
    assert helper.handle(cfg, {"op": "update", "id": "whisper-asr"})["error"] == "not_installed"
    compose = cfg.services / "wyoming-piper" / "compose.yml"
    compose.write_text("# installed copy\n")
    monkeypatch.setenv("FAIL", "1")
    assert not helper.handle(cfg, {"op": "configure", "id": "wyoming-piper", "env": {"PORT": "10224"}})["ok"]
    assert compose.read_text() == "# installed copy\n" and "PORT=10223" in (compose.parent / ".env").read_text()


def test_helper_unit_denylist_and_allowlist(helper_env, tmp_path):
    cfg, _ = helper_env
    for unit in ("NetworkManager.service", "tailscaled.service", "wg-quick@wg0.service", "rescue.service"):
        assert helper.handle(cfg, {"op": "unit", "unit": unit, "action": "stop"})["error"] == "refused", unit
    assert helper.handle(cfg, {"op": "unit", "unit": "comfyui.service", "action": "restart"})["ok"]
    # No allow-list file: fail closed, only the units of the shipped catalog (Ollama).
    cfg.unit_allow = tmp_path / "missing"
    for unit in ("comfyui.service", "nginx.service", "postgresql@17-main.service"):
        assert helper.handle(cfg, {"op": "unit", "unit": unit, "action": "restart"})["error"] == "refused", unit
    assert helper.handle(cfg, {"op": "unit", "unit": "ollama.service", "action": "restart"})["ok"]
    allow = tmp_path / "units.allow"
    allow.write_text("ollama.service\n")
    cfg.unit_allow = allow
    assert helper.handle(cfg, {"op": "unit", "unit": "comfyui.service", "action": "restart"})["error"] == "refused"
    assert helper.handle(cfg, {"op": "unit", "unit": "ollama.service", "action": "restart"})["ok"]


def test_helper_typed_values(helper_env):
    cfg, _ = helper_env
    bad = [
        {"PORT": "0.0.0.0:80"},
        {"PORT": "70000"},
        {"AI_WORKER_GPU": "-caps/../sda"},
        {"AI_WORKER_GPU": "99"},
        {"NVIDIA_LIB_DIR": "/etc/cron.d/x"},
        {"NVIDIA_LIB_DIR": "/usr/lib/../../etc"},
        {"UPSCALE_TILE": "512\n"},
    ]
    for env in bad:
        r = helper.handle(cfg, {"op": "install", "id": "modlab-ai-worker", "env": env})
        assert r["error"].startswith("bad_value"), env
    ok = helper.handle(cfg, {"op": "install", "id": "modlab-ai-worker", "env": {"AI_WORKER_GPU": "1", "PORT": "7861"}})
    assert ok["ok"]
    m = {"port_var": None}
    assert helper.value_ok({"type": "url"}, "http://127.0.0.1:11434", None)
    assert not helper.value_ok({"type": "url"}, "file:///etc/passwd", None)
    assert helper.value_ok({"type": "hostport"}, "0.0.0.0:11434", m["port_var"])
    assert helper.value_ok({"type": "version"}, "", None) and helper.value_ok({"type": "version"}, "0.13.5", None)
    assert not helper.value_ok({"type": "name"}, "../x", None)


def test_helper_protected_adopted_stack(helper_env):
    cfg, _ = helper_env
    for action in ("stop", "restart", "up"):
        assert helper.handle(cfg, {"op": "compose", "id": "aiverslag", "action": action})["error"] == "protected"


def test_install_without_docker_says_what_is_missing(helper_env, tmp_path):
    cfg, _ = helper_env
    req = {"op": "install", "id": "wyoming-piper"}
    cfg.docker = str(tmp_path / "no-such-docker")
    assert helper.handle(cfg, req)["error"] == "docker_missing"
    old = tmp_path / "docker-without-compose"
    old.write_text("#!/bin/sh\necho \"unknown shorthand flag: 'p' in -p\" >&2\nexit 125\n")
    old.chmod(0o755)
    cfg.docker = str(old)
    assert helper.handle(cfg, req)["error"] == "compose_missing"
    assert not (cfg.services / "wyoming-piper").exists()
    core = Path(helper.__file__).parent / "static" / "i18n"
    for lang in ("en", "nl"):
        texts = json.loads((core / f"{lang}.json").read_text())
        assert {"err.docker_missing", "err.compose_missing"} <= set(texts)


def test_open_webui_new_is_local_and_existing_keeps_its_address(helper_env):
    cfg, _ = helper_env
    d = cfg.services / "open-webui"
    bind = lambda: helper._read_env(d / ".env").get("BIND")  # noqa: E731
    assert helper.handle(cfg, {"op": "install", "id": "open-webui"})["ok"]
    assert bind() == "127.0.0.1" and "${BIND:-127.0.0.1}" in (d / "compose.yml").read_text()

    # An installation that listens on the network, with and without the setting in its file.
    for stored in ("PORT=3080\nBIND=0.0.0.0\n", "PORT=3080\n"):
        (d / ".env").write_text(stored)
        (d / "compose.yml").write_text("services: {} # as installed\n")
        assert helper.handle(cfg, {"op": "update", "id": "open-webui"})["ok"]
        assert (d / ".env").read_text() == stored and "as installed" in (d / "compose.yml").read_text()
        assert helper.handle(cfg, {"op": "configure", "id": "open-webui", "env": {"PORT": "3090"}})["ok"]
        assert bind() == "0.0.0.0"
    assert helper.handle(cfg, {"op": "configure", "id": "open-webui", "env": {"BIND": "127.0.0.1"}})["ok"]
    assert bind() == "127.0.0.1"
