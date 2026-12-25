import io
import json
import time
import zipfile

from lokaleai.plugins.gpu import current_slot, parse_gpus
from lokaleai.plugins.models import split_name
from lokaleai.plugins.usage import extract_tokens, parse_duration_ms, parse_gin


def run(client, coro_fn, *args):
    return client.portal.call(coro_fn, *args)


def test_plugin_list_and_toggle(admin):
    ids = [p["id"] for p in admin.get("/api/plugins").json()["plugins"]]
    assert ids == ["ollama", "models", "gpu", "usage", "services", "catalog"]
    assert admin.post("/api/plugins/gpu/enabled", json={"enabled": False}).status_code == 200
    assert admin.get("/api/p/gpu/status").status_code == 404
    assert admin.post("/api/plugins/gpu/enabled", json={"enabled": True}).status_code == 200
    assert admin.get("/api/p/gpu/status").status_code == 200


def test_plugin_config_validation(admin):
    assert admin.post("/api/plugins/gpu/config", json={"slots": "nope"}).status_code == 400
    slots = [{"name": "A", "start": 0, "end": 15}]
    assert admin.post("/api/plugins/gpu/config", json={"slots": slots, "unknown": 1}).status_code == 200
    cfg = next(p for p in admin.get("/api/plugins").json()["plugins"] if p["id"] == "gpu")["config"]
    assert cfg["slots"] == slots and "unknown" not in cfg


def test_ollama_load_unload_needs_confirm(admin, fake_ollama):
    assert admin.post("/api/p/ollama/load", json={"model": "qwen3:8b"}).status_code == 200
    st = admin.get("/api/p/ollama/status").json()
    assert st["reachable"] and [m["name"] for m in st["models"]] == ["qwen3:8b"]
    assert admin.post("/api/p/ollama/unload", json={"model": "qwen3:8b", "confirm": "qwen"}).status_code == 400
    assert admin.get("/api/p/ollama/status").json()["models"]
    assert admin.post("/api/p/ollama/unload", json={"model": "qwen3:8b", "confirm": "qwen3:8b"}).status_code == 200
    assert admin.get("/api/p/ollama/status").json()["models"] == []
    actions = [a["action"] for a in admin.get("/api/audit").json()]
    assert "model_unload" in actions and "model_load" in actions


def test_ollama_collector_history(admin):
    admin.post("/api/p/ollama/load", json={"model": "llama3.1:8b"})
    p = admin.ctx.plugins.plugins["ollama"]
    run(admin, p.collect, admin.ctx)
    hist = admin.get("/api/p/ollama/history?hours=1").json()
    assert "ollama.vram.llama3.1:8b" in hist
    admin.post("/api/p/ollama/unload", json={"model": "llama3.1:8b", "confirm": "llama3.1:8b"})


def test_models_list_pull_delete(admin):
    d = admin.get("/api/p/models/list").json()
    assert d["reachable"] and d["free"] > 0 and len(d["models"]) >= 3
    assert admin.post("/api/p/models/pull", json={"model": "bad name!"}).status_code == 400
    assert admin.post("/api/p/models/pull", json={"model": "tiny:1b"}).status_code == 200
    for _ in range(50):
        st = admin.get("/api/p/models/pulls").json().get("tiny:1b", {})
        if st.get("status") in {"success", "error"}:
            break
        time.sleep(0.05)
    assert st["status"] == "success" and st["total"] == 3000
    assert any(m["name"] == "tiny:1b" for m in admin.get("/api/p/models/list").json()["models"])
    assert admin.post("/api/p/models/delete", json={"model": "tiny:1b", "confirm": "nope"}).status_code == 400
    assert admin.post("/api/p/models/delete", json={"model": "tiny:1b", "confirm": "tiny:1b"}).status_code == 200


def test_models_same_blob_counted_once(admin, fake_ollama):
    lib = fake_ollama[1].state.library
    before = admin.get("/api/p/models/list").json()
    lib["llama3.1:latest"] = {**lib["llama3.1:8b"], "digest": "llama3.1:8b"}
    try:
        d = admin.get("/api/p/models/list").json()
    finally:
        lib.pop("llama3.1:latest")
    alias = next(m for m in d["models"] if m["name"] == "llama3.1:latest")
    assert alias["same_as"] == "llama3.1:8b"
    assert d["unique"] == before["unique"] and d["total"] == before["total"]


def test_models_delete_refuses_loaded(admin):
    admin.post("/api/p/ollama/load", json={"model": "qwen3:8b"})
    r = admin.post("/api/p/models/delete", json={"model": "qwen3:8b", "confirm": "qwen3:8b"})
    assert r.status_code == 409
    admin.post("/api/p/ollama/unload", json={"model": "qwen3:8b", "confirm": "qwen3:8b"})


def test_split_name():
    assert split_name("qwen3:8b") == ("library/qwen3", "8b")
    assert split_name("user/m") == ("user/m", "latest")
    assert split_name("hf.co/a/b:q4") is None


def test_gpu_status_and_collect(admin):
    admin.post("/api/plugins/gpu/config", json={"slots": [{"name": "X", "start": 0, "end": 60}]})
    st = admin.get("/api/p/gpu/status").json()
    assert st["available"] and st["gpus"][0]["mem_total"] == 8192
    assert st["slot_now"]["name"] == "X"
    assert st["processes"][0]["pid"] > 0
    run(admin, admin.ctx.plugins.plugins["gpu"].collect, admin.ctx)
    assert "gpu.0.mem" in admin.get("/api/p/gpu/history?hours=1").json()


def test_gpu_parsers():
    assert parse_gpus("0, u, RTX, 1, 2, 3, 4, [N/A], 5")[0]["power"] is None
    assert current_slot([{"name": "a", "start": 0, "end": 15}], 20) is None
    assert current_slot([{"bad": 1}], 1) is None


def test_usage_log_collector(admin, monkeypatch):
    monkeypatch.setenv("FAKE_LOG_TS", str(int(time.time()) - 5))  # same lines on both runs
    admin.post("/api/plugins/usage/config", json={"clients": {"10.0.0.5": "Media"}})
    p = admin.ctx.plugins.plugins["usage"]
    admin.ctx.db.set_setting("usage.log_since", time.time() - 120)
    run(admin, p.collect, admin.ctx)
    run(admin, p.collect, admin.ctx)  # second run must not double count
    s = admin.get("/api/p/usage/summary?hours=1").json()
    by = {x["client"]: x for x in s["clients"]}
    assert by["Media"]["requests"] == 1 and by["10.0.0.6"]["requests"] == 1
    assert "127.0.0.1" not in by  # /api/ps noise filtered
    tl = admin.get("/api/p/usage/timeline?hours=1").json()
    assert "Media" in tl["requests"]


def test_usage_parsers():
    ev = parse_gin('[GIN] 2026/12/13 - 18:00:00 | 200 |  1m2.5s |  10.1.2.3 | POST     "/api/chat"')
    assert ev["ip"] == "10.1.2.3" and ev["duration_ms"] == 62500 and ev["path"] == "/api/chat"
    assert parse_duration_ms("350.1ms") == 350.1
    assert parse_duration_ms("120µs") == 0.12
    assert extract_tokens('{"a":1}\n{"done":true,"prompt_eval_count":5,"eval_count":7}\n') == (5, 7)
    assert extract_tokens('data: {"usage":{"prompt_tokens":3,"completion_tokens":4}}\ndata: [DONE]') == (3, 4)
    assert extract_tokens("nothing") == (None, None)


def test_metering_proxy(admin):
    from fastapi.testclient import TestClient

    from lokaleai.plugins.usage import build_proxy

    # X-Client-Name only counts when it is one of the configured client names.
    admin.post("/api/plugins/usage/config", json={"clients": {"10.9.9.9": "ModLab"}})
    proxy = build_proxy(admin.ctx, admin.ctx.plugins.plugins["usage"])
    with TestClient(proxy) as pc:
        r = pc.post(
            "/api/chat",
            json={"model": "qwen3:8b", "messages": [{"role": "user", "content": "hoi"}]},
            headers={"X-Client-Name": "ModLab"},
        )
        assert r.status_code == 200 and '"eval_count": 34' in r.text
        r = pc.post("/api/generate", json={"model": "llama3.1:8b", "prompt": "x", "stream": False})
        assert r.json()["response"] == "Hallo"
        assert pc.get("/api/tags").status_code == 200
    s = admin.get("/api/p/usage/summary?hours=1").json()
    by = {x["client"]: x for x in s["clients"]}
    assert by["ModLab"]["tokens_in"] == 12 and by["ModLab"]["tokens_out"] == 34
    assert by["ModLab"]["models"] == ["qwen3:8b"]
    assert len(s["clients"]) == 2  # GET /api/tags is not counted
    st = admin.get("/api/p/ollama/status").json()
    used = {m["name"]: m["used_by"] for m in st["models"]}
    assert used["qwen3:8b"] == ["ModLab"]
    for m in list(used):
        admin.post("/api/p/ollama/unload", json={"model": m, "confirm": m})


def test_services(admin):
    url = admin.ctx.settings.ollama_url + "/api/version"
    admin.post(
        "/api/plugins/services/config",
        json={"services": [{"name": "Ollama", "url": url}, {"name": "Dood", "url": "http://127.0.0.1:9/"}]},
    )
    run(admin, admin.ctx.plugins.plugins["services"].collect, admin.ctx)
    s = {x["name"]: x for x in admin.get("/api/p/services/status").json()["services"]}
    assert s["Ollama"]["up"] and s["Ollama"]["uptime"] == 100.0
    assert not s["Dood"]["up"]


def test_external_plugin_install_disabled(admin):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("manifest.json", json.dumps({"id": "hello"}))
        z.writestr("plugin.py", "")
    r = admin.post("/api/plugins/install", files={"file": ("p.zip", buf.getvalue())})
    assert r.status_code == 403


def test_external_plugin_install_and_load(admin, settings):
    from lokaleai.main import create_app

    admin.ctx.settings.allow_external_plugins = True
    bad = io.BytesIO()
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("manifest.json", json.dumps({"id": "hello"}))
        z.writestr("../evil.py", "")
        z.writestr("plugin.py", "")
    assert admin.post("/api/plugins/install", files={"file": ("p.zip", bad.getvalue())}).status_code == 400
    buf = io.BytesIO()
    code = (
        "from fastapi import APIRouter\nfrom lokaleai.plugins import Plugin\n"
        "class P(Plugin):\n    id='hello'\n    name={'en':'Hello'}\n"
        "    def router(self):\n        r=APIRouter()\n        r.get('/hi')(lambda: {'hi': 1})\n        return r\n"
        "PLUGIN=P()\n"
    )
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("manifest.json", json.dumps({"id": "hello"}))
        z.writestr("plugin.py", code)
        z.writestr("ui.js", "export default {render(){}}")
    r = admin.post("/api/plugins/install", files={"file": ("p.zip", buf.getvalue())})
    assert r.status_code == 200 and r.json()["restart_required"]
    settings.allow_external_plugins = True
    app2 = create_app(settings, start_background=False)
    assert "hello" in app2.state.ctx.plugins.plugins


def test_about_and_self_update(admin, monkeypatch):
    from lokaleai import updates

    a = admin.get("/api/about").json()
    assert a["version"] and a["update_available"] is False and a["sponsor_url"] and a["bmc_url"]
    assert admin.post("/api/updates/start", json={"confirm": True}).status_code == 409  # no update repo
    admin.ctx.settings.update_repo = "owner/repo"
    admin.ctx.settings.managed_by = "clusterforge"
    assert admin.post("/api/updates/start", json={"confirm": True}).json()["detail"] == "managed_by_clusterforge"
    admin.ctx.settings.managed_by = "docker"
    assert admin.post("/api/updates/start", json={"confirm": True}).json()["detail"] == "managed_by_docker"
    admin.ctx.settings.managed_by = ""

    async def fake_releases(c, force=False):
        return [{"tag": "v99.0.0", "name": "v99.0.0", "published_at": None, "url": None, "notes": "## 99.0.0\n- New"}]

    monkeypatch.setattr(updates, "releases", fake_releases)
    u = admin.get("/api/updates").json()
    assert u["update_available"] and u["latest"] == "v99.0.0" and u["newer"][0]["notes"].startswith("## 99")
    assert admin.post("/api/updates/start", json={"confirm": False}).status_code == 400
    assert admin.post("/api/updates/start", json={"confirm": True}).status_code == 200
    assert admin.ctx.settings.update_trigger.exists()
    admin.ctx.settings.update_log.write_text("line 1\nline 2\n")
    admin.ctx.settings.update_status.write_text('{"state": "running"}')
    r = admin.get("/api/updates/log?offset=0").json()
    assert r["text"] == "line 1\nline 2\n" and r["status"]["state"] == "running"
    assert admin.get(f"/api/updates/log?offset={r['offset']}").json()["text"] == ""
    assert admin.post("/api/updates/start", json={"confirm": True}).status_code == 409  # running


def test_crash_reporter(admin):
    from fastapi.routing import APIRoute

    from lokaleai import crash

    def boom():
        raise RuntimeError("kapot password=hunter2")

    admin.app.router.routes.insert(0, APIRoute("/api/boom", boom, methods=["GET"]))  # before the static mount

    with_errors = admin.__class__(admin.app, raise_server_exceptions=False, cookies=admin.cookies)
    with_errors.headers["X-LAI-Page"] = admin.headers["X-LAI-Page"]
    r = with_errors.get("/api/boom")
    assert r.status_code == 500 and r.json()["detail"] == "internal_error" and r.json()["crash_id"]
    with_errors.get("/api/boom")
    d = admin.get("/api/crash").json()
    row = next(x for x in d["crashes"] if "kapot" in x["message"])
    assert row["count"] == 2 and "hunter2" not in row["message"] + (row["detail"] or "")
    assert row["issue_url"].startswith("https://github.com/jbogaert-labs/homeneuron/issues/new?")
    assert admin.post("/api/crash/client", json={"message": "TypeError: x is undefined", "page": "#/p/gpu"}).json()["ok"]
    txt = admin.get("/api/crash/export?fmt=txt")
    assert txt.status_code == 200 and "attachment" in txt.headers["content-disposition"] and "TypeError" in txt.text
    assert admin.post("/api/crash/settings", json={"enabled": False, "client_errors": False}).status_code == 200
    assert crash.record(admin.ctx, "test", "ignored") is None
    assert admin.delete("/api/crash").status_code == 200
    assert admin.get("/api/crash").json()["crashes"] == []


def test_openapi_needs_login_and_security_txt(client):
    assert client.get("/openapi.json").status_code == 404
    assert client.get("/api/openapi.json").status_code == 401
    r = client.get("/.well-known/security.txt")
    assert r.status_code == 200 and r.text.startswith("Contact: https://github.com/") and "Expires: " in r.text


def test_update_repo_defaults(monkeypatch):
    from lokaleai.config import OFFICIAL_REPO, _update_repo

    old = [(v, OFFICIAL_REPO) for v in ("", "Jonasz1996/lokale-ai", "jbogaert-labs/lokale-ai")]
    for v, want in [*old, ("off", ""), ("me/fork", "me/fork")]:
        monkeypatch.setenv("LAI_UPDATE_REPO", v)
        assert _update_repo() == want
    monkeypatch.delenv("LAI_UPDATE_REPO")
    assert _update_repo() == OFFICIAL_REPO


def test_static_and_headers(client):
    r = client.get("/")
    assert r.status_code == 200 and "HomeNeuron" in r.text
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert client.get("/i18n/nl.json").json()["overview"] == "Overzicht"
    for pid in ["ollama", "models", "gpu", "usage", "services", "catalog"]:
        assert client.get(f"/plugins/{pid}.js").status_code == 200


def test_disk_free_unreadable_dir(admin, tmp_path):
    from lokaleai.plugins.models import disk_free

    locked = tmp_path / "locked"
    (locked / "models").mkdir(parents=True)
    locked.chmod(0)
    try:
        admin.ctx.settings.ollama_models_dir = str(locked / "models")
        assert disk_free(admin.ctx) > 0
        assert admin.get("/api/p/models/list").status_code == 200
    finally:
        locked.chmod(0o755)


def test_detect_suggest_and_add(admin, monkeypatch):
    from lokaleai.plugins import detect, services

    monkeypatch.setattr(services, "listening_ports", lambda: {11434, 7860, 8095, 22, 9999})

    async def units():
        return ["ollama.service", "aiverslag-web.service", "cron.service", "jarvis.service"]

    monkeypatch.setattr(services, "running_units", units)

    async def probes(c, ports):
        return {11434: True, 7860: True}

    monkeypatch.setattr(services, "probe_known", probes)
    admin.ctx.db.execute(
        "INSERT INTO requests(ts,client,source,endpoint) VALUES(?,?,?,?)", (time.time(), "Media", "proxy", "/api/chat")
    )
    found = admin.get("/api/p/services/detect").json()["found"]
    names = [f["name"] for f in found]
    assert "Ollama" in names and "ModLab AI worker" in names and "LabSentry" in names
    assert "jarvis" in names and "Port 9999" in names and "Media" not in names  # clients live under Usage
    assert not any("cron" in n for n in names) and "Port 8095" not in names and "Port 22" not in names
    ol = next(f for f in found if f["name"] == "Ollama")
    assert ol["url"].endswith(":11434/api/version") and ol["unit"] == "ollama.service"
    add = [{"name": "Ollama", "url": ol["url"], "unit": "ollama.service"}]
    assert admin.post("/api/p/services/add", json={"services": add}).status_code == 200
    assert admin.post("/api/p/services/add", json={"services": add}).status_code == 400
    assert admin.post("/api/p/services/add", json={"services": [{"name": "x", "unit": "a;rm"}]}).status_code == 422
    names2 = [f["name"] for f in admin.get("/api/p/services/detect").json()["found"]]
    assert "Ollama" not in names2
    assert detect.listening_ports("/nonexistent") == set()
    assert ol["purpose"]


def test_detect_unit_matching_and_probes():
    from lokaleai.plugins.detect import suggest, unit_matches

    assert unit_matches("llama-server.service", ["llama-server"])
    assert not unit_matches("ollama.service", ["llama-server", "llamacpp"])
    assert unit_matches("comfyui.service", ["comfyui"])
    # A port that does not answer on the known path is reported as an unknown port, not as vLLM.
    found = suggest({8000}, ["ollama.service"], [], ["127.0.0.1", "192.168.1.5"], {8095}, probes={8000: False})
    names = [f["name"] for f in found]
    assert "vLLM / OpenAI-compatible" not in names and "Port 8000" in names and "llama.cpp server" not in names
    assert "127.0.0.1" not in names and "192.168.1.5" not in names


def test_services_edit_and_forget(admin):
    admin.post("/api/plugins/services/config", json={"services": [{"name": "A", "url": "http://127.0.0.1:9/"}]})
    assert admin.post("/api/p/services/edit", json={"name": "A", "new_name": "ModLab", "purpose": "Forza"}).status_code == 200
    s = admin.get("/api/p/services/status").json()["services"]
    assert s[0]["name"] == "ModLab" and s[0]["purpose"] == "Forza"
    assert admin.post("/api/p/services/edit", json={"name": "A"}).status_code == 404
    assert admin.post("/api/p/services/forget", json={"name": "ModLab"}).status_code == 200
    assert admin.get("/api/p/services/status").json()["services"] == []


def test_services_tidy(admin, monkeypatch):
    from lokaleai.plugins import services

    async def loadstate(unit):
        return "not-found" if "jarvis" in unit else "loaded"

    async def units():
        return ["ollama.service", "llm-api.service", "aiverslag-web.service"]

    async def probes(c, ports):
        return {p: p in (11434, 7860) for p in ports}

    async def info(unit):
        return {
            "llm-api.service": {
                "Description": "LLM FastAPI Service",
                "ExecStart": "{ path=/x ; argv[]=uvicorn main:app --port 8000 }",
            }
        }.get(unit, {})

    async def first_ok(c, port):
        return f"http://127.0.0.1:{port}/docs" if port == 8000 else ""

    monkeypatch.setattr(services, "unit_loadstate", loadstate)
    monkeypatch.setattr(services, "running_units", units)
    monkeypatch.setattr(services, "listening_ports", lambda: {11434, 8000, 7860})
    monkeypatch.setattr(services, "probe_known", probes)
    monkeypatch.setattr(services, "unit_info", info)
    monkeypatch.setattr(services, "first_ok", first_ok)
    admin.post(
        "/api/plugins/services/config",
        json={
            "services": [
                {"name": "Ollama", "url": "http://127.0.0.1:11434/api/version", "unit": "ollama.service"},
                {"name": "vLLM / OpenAI-compatible", "url": "http://127.0.0.1:8000/v1/models"},
                {"name": "llama.cpp server", "url": "http://127.0.0.1:8080/health", "unit": "ollama.service"},
                {"name": "openjarvis", "url": "", "unit": "openjarvis.service"},
                {"name": "127.0.0.1", "url": "", "client": "127.0.0.1"},
                {"name": "AI worker (Gradio / Real-ESRGAN)", "url": "http://127.0.0.1:7860/"},
                {"name": "ModLab AI worker", "url": "http://127.0.0.1:7860/health"},
            ]
        },
    )
    admin.ctx.db.execute(
        "INSERT INTO requests(ts,client,source,endpoint) VALUES(?,?,?,?)", (time.time(), "192.168.1.30", "log", "/api/chat")
    )
    p = admin.ctx.plugins.plugins["services"]
    run(admin, p.tidy, admin.ctx)
    s = {x["name"]: x for x in admin.get("/api/p/services/status").json()["services"]}
    assert "AI worker (Gradio / Real-ESRGAN)" not in s
    assert "openjarvis" not in s and "vLLM / OpenAI-compatible" not in s and "llama.cpp server" not in s
    assert "llm-api" in s and s["llm-api"]["purpose"] == "LLM FastAPI Service"
    assert "ModLab AI worker" in s and s["ModLab AI worker"]["purpose"]["nl"]
    assert "LabSentry" in s
    assert "192.168.1.30" not in s and "127.0.0.1" not in s  # clients are not services
    assert s["Ollama"]["requests_24h"] == 1
    assert any("192.168.1.30" in u for u in s["Ollama"]["used_by"])  # may carry a reverse-DNS name
    cfg = next(x for x in admin.get("/api/plugins").json()["plugins"] if x["id"] == "services")["config"]
    assert next(x for x in cfg["services"] if x["name"] == "llm-api")["url"].endswith(":8000/docs")
    # Removed by hand stays removed.
    assert admin.post("/api/p/services/forget", json={"name": "llm-api"}).status_code == 200
    run(admin, p.tidy, admin.ctx)
    assert "llm-api" not in {x["name"] for x in admin.get("/api/p/services/status").json()["services"]}
    assert services.exec_port("/usr/bin/gunicorn --bind 0.0.0.0:8088 app") == 8088
    assert services.exec_port("python main.py") is None


def test_native_catalog_service_has_unit(admin, helper_env):
    from lokaleai.plugins.catalog import CatalogPlugin, load_catalog

    cfg, _ = helper_env
    admin.ctx.settings.helper_socket = cfg.socket
    m = load_catalog()["ollama"]
    admin.portal.call(CatalogPlugin()._add_service, admin.ctx, m, {"OLLAMA_HOST": ""})
    svc = next(x for x in admin.get("/api/plugins").json()["plugins"] if x["id"] == "services")["config"]["services"]
    row = next(x for x in svc if x.get("catalog") == "ollama")
    assert row["unit"] == "ollama.service"
    body = {"name": row["name"], "action": "restart", "confirm": row["name"]}
    assert admin.post("/api/p/services/action", json=body).status_code == 200  # goes to systemctl, not compose


def test_add_detected_service_with_bilingual_purpose(admin):
    add = [{"name": "Ollama", "url": "http://127.0.0.1:9/", "purpose": {"en": "Runs models", "nl": "Draait modellen"}}]
    assert admin.post("/api/p/services/add", json={"services": add}).status_code == 200
    s = {x["name"]: x for x in admin.get("/api/p/services/status").json()["services"]}
    assert s["Ollama"]["purpose"]["nl"] == "Draait modellen"


def test_proxy_tokens_long_answer_and_manage_block(admin):
    from fastapi.testclient import TestClient

    from lokaleai.plugins.usage import build_proxy, extract_tokens

    long = '{"model":"m","response":"' + "x" * 30000 + '","done":true,"prompt_eval_count":11,"eval_count":22}'
    assert extract_tokens(long[-4096:]) == (11, 22)
    proxy = build_proxy(admin.ctx, admin.ctx.plugins.plugins["usage"])
    with TestClient(proxy) as pc:
        assert pc.request("DELETE", "/api/delete", json={"model": "x"}).status_code == 403
        assert pc.post("/api/pull", json={"model": "x"}).status_code == 403
        for sneaky in ("/api//pull", "/API/Pull", "/x/../api/pull", "/api/./delete", "/api%2Fpull"):
            assert pc.post(sneaky, json={"model": "x"}).status_code == 403, sneaky
        # Double-encoded paths would be decoded again by Ollama: refused before anything is forwarded.
        for sneaky in ("/api%252Fpull", "/api/%2564elete", "/api%255Cpull"):
            assert pc.post(sneaky, json={"model": "x"}).status_code in (400, 403), sneaky
        # Allow-list: endpoints that are not for metered clients are refused.
        assert pc.post("/api/something-new", json={}).status_code == 403
        assert pc.get("/api/tags").status_code == 200
        pc.post("/api/chat", json={"model": "m", "messages": []}, headers={"X-Client-Name": "Spoofed"})
    s = admin.get("/api/p/usage/summary?hours=1").json()
    assert "Spoofed" not in {x["client"] for x in s["clients"]}
    admin.ctx.settings.proxy_key = "k3y"
    try:
        with TestClient(build_proxy(admin.ctx, admin.ctx.plugins.plugins["usage"])) as pc:
            assert pc.get("/api/tags").status_code == 401
            assert pc.get("/api/tags", headers={"Authorization": "Bearer k3y"}).status_code == 200
            assert pc.get("/api/tags", headers={"X-LAI-Proxy-Key": "k3y"}).status_code == 200
    finally:
        admin.ctx.settings.proxy_key = ""
    assert admin.get("/api/p/usage/summary?hours=nan").status_code == 422
    assert admin.get("/api/p/usage/summary?hours=-5").status_code == 422


def test_keep_alive_forever_is_a_number(admin, fake_ollama):
    assert admin.post("/api/p/ollama/load", json={"model": "qwen3:8b", "keep_alive": "30"}).status_code == 422
    assert admin.post("/api/p/ollama/load", json={"model": "qwen3:8b", "keep_alive": "-1"}).status_code == 200
    admin.post("/api/p/ollama/unload", json={"model": "qwen3:8b", "confirm": "qwen3:8b"})


def test_audit_limit_and_healthz(admin):
    assert len(admin.get("/api/audit?limit=-1").json()) <= 1
    h = admin.get("/healthz").json()
    assert h["ok"] and h["db"]


def test_client_named_later_is_listed_once(admin):
    """Requests from before (address) and after (name) an app got its name are the same app."""
    admin.post("/api/plugins/usage/config", json={"clients": {"10.0.0.5": "Media"}})
    admin.post(
        "/api/plugins/services/config", json={"services": [{"name": "Ollama", "url": "http://127.0.0.1:11434/api/version"}]}
    )
    for client in ("10.0.0.5", "Media"):
        admin.ctx.db.execute(
            "INSERT INTO requests(ts,client,source,endpoint) VALUES(?,?,?,?)", (time.time(), client, "log", "/api/chat")
        )
    rows = {x["name"]: x for x in admin.get("/api/p/services/status").json()["services"]}
    assert rows["Ollama"]["used_by"].count("Media") == 1


def test_downloads_do_not_name_the_user(admin):
    """Who started one is in the audit log, for administrators."""
    assert admin.post("/api/p/models/pull", json={"model": "tiny:1b", "force": True}).status_code == 200
    pulls = admin.get("/api/p/models/pulls").json()
    assert list(pulls) == ["tiny:1b"] and "admin" not in str(pulls)
    assert any(r["action"] == "model_pull" and r["username"] == "admin" for r in admin.get("/api/audit").json())
