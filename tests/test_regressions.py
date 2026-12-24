"""One test per fixed bug, so that it stays fixed."""

import asyncio
import json
import socket
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from lokaleai import helper, updates
from lokaleai.db import DB
from lokaleai.main import admin_cli, create_app, env_value
from lokaleai.plugins import catalog, models, services, usage
from lokaleai.security import seal, totp_now
from tests.conftest import setup_admin

PW = "correct horse battery"


def run(client, fn, *args):
    return client.portal.call(fn, *args)


def stored(admin, pid="services") -> dict:
    return admin.ctx.db.get_setting(f"plugin.{pid}", {}) or {}


def config(admin, pid, **body):
    return admin.post(f"/api/plugins/{pid}/config", json=body)


# -------------------------------------------------------- accounts and settings --
def test_capitals_in_the_user_name(admin):
    admin.post("/api/auth/logout")
    r = admin.post("/api/auth/login", json={"username": "ADMIN", "password": PW})
    assert r.status_code == 200 and r.json()["mfa_required"]


def test_two_names_that_differ_in_capitals(admin):
    admin.ctx.db.execute("DROP INDEX users_name")  # a database from before names were unique without capitals
    db = admin.ctx.db
    db.execute(
        "INSERT INTO users(username,pw_hash,role,created) SELECT 'Admin',pw_hash,'viewer',0 FROM users WHERE username='admin'"
    )
    from lokaleai.auth import find_user

    assert find_user(db, "Admin")["role"] == "viewer" and find_user(db, "admin")["role"] == "admin"
    assert find_user(db, "ADMIN") is None  # not a guess


def test_unreadable_mfa_seed_is_named(admin):
    admin.post("/api/auth/logout")
    assert admin.post("/api/auth/login", json={"username": "admin", "password": PW}).status_code == 200
    admin.ctx.settings.secret_key = "another key"
    admin.ctx.db.execute("UPDATE users SET totp_secret=?", (seal(admin.totp_secret, "the key it was sealed with"),))
    r = admin.post("/api/auth/mfa", json={"code": totp_now(admin.totp_secret)})
    assert (r.status_code, r.json()["detail"]) == (409, "mfa_seed_unreadable")


def test_retention_zero_keeps_everything(tmp_path):
    db = DB(tmp_path / "a.db")
    db.execute("INSERT INTO requests(ts,client,source,endpoint) VALUES(1000,'a','log','/api/chat')")
    db.prune(0)
    assert db.one("SELECT COUNT(*) AS n FROM requests")["n"] == 1
    db.prune(30)
    assert db.one("SELECT COUNT(*) AS n FROM requests")["n"] == 0


def test_settings_with_the_wrong_shape(admin):
    for pid, body in (
        ("gpu", {"slots": [1, 2]}),
        ("usage", {"clients": ["10.0.0.1"]}),
        ("usage", {"clients": {"10.0.0.1": 5}}),
        ("services", {"services": ["Ollama"]}),
        ("services", {"services": [{"url": "http://127.0.0.1/"}]}),
        ("services", {"protected": {"a": 1}}),
    ):
        assert config(admin, pid, **body).status_code == 400, (pid, body)
    for raw in ("{", '{"slots": NaN}', "[" * 100_000):
        r = admin.post("/api/plugins/gpu/config", content=raw, headers={"Content-Type": "application/json"})
        assert r.status_code == 400, raw[:20]


def test_wrong_values_from_an_older_version(admin):
    db = admin.ctx.db
    db.set_setting("plugin.usage", {"clients": ["x"]})
    db.set_setting("plugin.gpu", {"slots": "x", "process_labels": 3})
    db.set_setting("plugin.services", {"services": [1, {"name": "A", "url": "http://127.0.0.1:9/"}], "protected": 4})
    for url in ("/api/p/usage/summary", "/api/p/gpu/status", "/api/p/services/status", "/api/p/catalog/list", "/api/plugins"):
        assert admin.get(url).status_code == 200, url


def test_one_wrong_entry_does_not_hide_the_others(admin):
    db, plugins = admin.ctx.db, admin.ctx.plugins.plugins
    db.set_setting("plugin.usage", {"clients": {"10.0.0.1": "Media", "10.0.0.2": 5}})
    db.set_setting("plugin.gpu", {"slots": [{"name": "A", "start": 0, "end": 5}, 7]})
    rows = [{"name": "A", "url": "http://127.0.0.1:9/", "unit": 4}, {"url": "http://127.0.0.1:9/"}, {"name": 3}, {"name": "B"}]
    db.set_setting("plugin.services", {"services": rows, "protected": ["x", 1], "auto_tidy": False})
    assert plugins["usage"].config(admin.ctx)["clients"] == {"10.0.0.1": "Media"}
    assert [s["name"] for s in plugins["gpu"].config(admin.ctx)["slots"]] == ["A"]
    assert plugins["services"].config(admin.ctx)["protected"] == ["x"]
    assert [s["name"] for s in admin.get("/api/p/services/status").json()["services"]] == ["A", "B"]
    run(admin, plugins["services"].tidy, admin.ctx)


def test_plugin_that_is_off_stays_off(admin):
    admin.post("/api/plugins/gpu/enabled", json={"enabled": False})
    assert admin.get("/api/p/gpu/status").status_code == 404
    assert admin.get("/api/p/gpu/status?_pid=usage").status_code == 404
    assert admin.get("/api/p/gpu/status?pid=usage").status_code == 404


# ---------------------------------------------------------------- command line --
def test_cli_reads_quotes_and_makes_no_database(tmp_path, monkeypatch, capsys):
    assert env_value(' "/srv/a b" ') == "/srv/a b" and env_value("'x'") == "x" and env_value('"') == '"'
    monkeypatch.setenv("LAI_DATA_DIR", str(tmp_path / "nothing"))
    assert admin_cli(["list"]) == 1
    assert "No database" in capsys.readouterr().err and not (tmp_path / "nothing").exists()


def test_cli_checks_the_name(admin, monkeypatch, capsys):
    monkeypatch.setenv("LAI_DATA_DIR", str(admin.ctx.settings.data_dir))
    assert admin_cli(["create-admin", "two words"]) == 1
    assert "Not a valid user name" in capsys.readouterr().err
    assert admin_cli(["reset-mfa", "Admin"]) == 0


# --------------------------------------------------------------------- updates --


def test_update_check_follows_a_renamed_repository(admin):
    """GitHub answers 301 for the old name. Only this request follows it, not everything the app asks for."""
    asked = []

    def github(request):
        asked.append(request.url.path)
        if request.url.path == "/repos/me/old/releases":
            return httpx.Response(301, headers={"location": "https://api.github.com/repositories/1/releases?per_page=20"})
        return httpx.Response(200, json=[{"tag_name": "v99.0.0", "html_url": "https://github.com/me/new/releases/tag/v99.0.0"}])

    c = admin.ctx
    c.http, c.settings.update_repo = httpx.AsyncClient(transport=httpx.MockTransport(github)), "me/old"
    u = admin.get("/api/updates?refresh=1").json()
    assert asked == ["/repos/me/old/releases", "/repositories/1/releases"]
    assert u["latest"] == "v99.0.0" and not u["check_failed"]
    assert c.http.follow_redirects is False


def test_interrupted_update_does_not_block_the_next_one(admin, monkeypatch):
    s = admin.ctx.settings
    s.update_repo, s.managed_by = "acme/app", ""

    async def newer(c, force=False):
        return [{"tag": "v99.0.0", "name": "v99.0.0", "published_at": None, "url": None, "notes": ""}]

    monkeypatch.setattr(updates, "releases", newer)
    s.update_trigger.write_text("x")
    s.update_status.write_text(json.dumps({"state": "running", "started": time.time(), "pid": 2**22 + 7}))
    u = admin.get("/api/updates").json()
    assert u["status"]["state"] == "failed" and u["status"]["message"] == "interrupted" and not u["pending"]
    assert admin.post("/api/updates/start", json={"confirm": True}).status_code == 200


def test_failed_check_is_not_up_to_date(admin, monkeypatch):
    admin.ctx.settings.update_repo = "acme/app"

    async def down(*a, **k):
        raise httpx.ConnectError("no")

    monkeypatch.setattr(admin.ctx.http, "get", down)
    u = admin.get("/api/updates?refresh=1").json()
    assert u["check_failed"] and not u["latest"] and not u["update_available"]
    assert admin.get("/api/about").json()["check_failed"]
    r = admin.post("/api/updates/start", json={"confirm": True})
    assert (r.status_code, r.json()["detail"]) == (502, "update_check_failed")


# ---------------------------------------------------------------------- Ollama --
def test_ollama_down_is_a_clear_answer(admin):
    admin.ctx.settings.ollama_url = "http://127.0.0.1:9"
    for url, body in (("load", {"model": "a:b"}), ("unload", {"model": "a:b", "confirm": "a:b"})):
        r = admin.post(f"/api/p/ollama/{url}", json=body)
        assert r.status_code == 502 and r.json()["detail"].startswith("ollama_error"), url


def test_load_list_without_the_library_plugin(admin):
    admin.post("/api/plugins/models/enabled", json={"enabled": False})
    assert "qwen3:8b" in admin.get("/api/p/ollama/models").json()["models"]


def test_embedding_model_is_loaded_with_embed(admin, monkeypatch):
    asked = []

    async def post(url, json=None, timeout=None):
        asked.append(url.rsplit("/", 1)[1])
        if asked[-1] == "generate":
            return httpx.Response(400, json={"error": '"nomic-embed-text:latest" does not support generate'})
        return httpx.Response(200, json={})

    monkeypatch.setattr(admin.ctx.http, "post", post)
    assert admin.post("/api/p/ollama/load", json={"model": "nomic-embed-text:latest"}).status_code == 200
    assert asked == ["generate", "embed"]


def test_ended_downloads_leave_the_list(admin):
    now = time.time()
    admin.ctx.state["pulls"] = {
        "old:1": {"status": "success", "finished": now - models.SHOW_ENDED_S - 1},
        "new:1": {"status": "success", "finished": now},
        "busy:1": {"status": "pulling abc"},
    }
    assert set(admin.get("/api/p/models/pulls").json()) == {"new:1", "busy:1"}


def test_download_can_be_cancelled_during_the_size_check(admin, monkeypatch):
    seen = []

    async def estimate(c, model):  # someone presses Cancel while the registry is asked
        seen.append(await asyncio.to_thread(admin.post, "/api/p/models/pulls/cancel", json={"model": model}))
        return {"fits": True}

    monkeypatch.setattr(models, "estimate_size", estimate)
    assert admin.post("/api/p/models/pull", json={"model": "tiny:1b"}).status_code == 200
    assert seen[0].status_code == 200
    assert not admin.ctx.state["pulls"] and not admin.ctx.state.get("pull_tasks")


def test_download_that_could_not_start_can_be_tried_again(admin, monkeypatch):
    audit = admin.ctx.db.audit

    def broken(*_):
        raise OSError(5, "i/o error")

    monkeypatch.setattr(admin.ctx.db, "audit", broken)
    with pytest.raises(OSError):
        admin.post("/api/p/models/pull", json={"model": "tiny:1b", "force": True})
    monkeypatch.setattr(admin.ctx.db, "audit", audit)
    assert admin.post("/api/p/models/pull", json={"model": "tiny:1b", "force": True}).status_code == 200


def test_no_free_space_from_a_hidden_directory(tmp_path):
    f = tmp_path / "mountinfo"
    f.write_text("36 35 0:26 / / rw - ext4 /dev/sda1 rw\n40 36 0:26 /systemd/inaccessible/dir /home ro - tmpfs tmpfs ro\n")
    assert models.hidden_dirs(str(f)) == ["/home"]


# ----------------------------------------------------------------------- usage --
def proxy(admin):
    return TestClient(usage.build_proxy(admin.ctx, admin.ctx.plugins.plugins["usage"]))


def rows(admin):
    return [dict(r) for r in admin.ctx.db.all("SELECT * FROM requests ORDER BY id")]


def test_proxy_counts_failures_and_large_requests(admin):
    with proxy(admin) as pc:
        big = {"model": "qwen3:8b", "messages": [{"role": "user", "content": 'say \\"model\\": \\"x\\" ' + "y" * 9_000_000}]}
        assert pc.post("/api/chat", json=big).status_code == 200
        admin.ctx.settings.ollama_url, url = "http://127.0.0.1:9", admin.ctx.settings.ollama_url
    try:
        with proxy(admin) as pc:
            assert pc.post("/api/chat", json={"model": "a", "messages": []}).status_code == 502
    finally:
        admin.ctx.settings.ollama_url = url
    got = [(r["model"], r["status"]) for r in rows(admin)]
    assert got == [("qwen3:8b", 200), ("a:latest", 502)]


def test_tokens_that_were_not_measured(admin):
    admin.ctx.db.execute(
        "INSERT INTO requests(ts,client,source,endpoint) VALUES(?,?,?,?)", (time.time(), "a", "log", "/api/chat")
    )
    assert admin.get("/api/p/usage/summary?hours=1").json()["clients"][0]["tokens_in"] is None


def test_local_requests_beside_the_proxy_are_counted():
    ends = {"/api/chat": [100.4]}
    line = {"path": "/api/chat", "ts": 100}
    assert usage._was_proxied(ends, line)
    assert not usage._was_proxied(ends, line)  # the second one did not come through the proxy


def gin(ago, ip, method, path):
    stamp = time.strftime("%Y/%m/%d - %H:%M:%S", time.localtime(time.time() - ago))
    return f'[GIN] {stamp} | 200 | 1s | {ip} | {method} "{path}"'


def read_log(admin, tmp_path, *lines):
    f = tmp_path / "log"
    f.write_text("#!/bin/sh\ncat <<'END'\n" + "\n".join(lines) + "\nEND\n")
    f.chmod(0o755)
    admin.ctx.settings.ollama_log_cmd = str(f)
    run(admin, admin.ctx.plugins.plugins["usage"].collect, admin.ctx)


def test_uncounted_proxy_requests_are_not_a_local_app(admin, tmp_path):
    with proxy(admin) as pc:
        pc.get("/v1/models/a")
        assert pc.get("/v1/models").status_code < 500
    ended = admin.ctx.state["proxy_ended"]
    assert [path for path, _ in ended] == ["/v1/models/a", "/v1/models"]
    admin.ctx.state["proxy_ended"] = [("/api/pull", time.time() - 30)]
    admin.ctx.settings.proxy_enabled = True
    read_log(admin, tmp_path, gin(30, "127.0.0.1", "POST", "/api/pull"), gin(20, "127.0.0.1", "GET", "/v1/models"),
             gin(10, "127.0.0.1", "POST", "/api/chat"))  # fmt: skip
    assert [r["endpoint"] for r in rows(admin)] == ["/api/chat"]


def test_requests_of_the_proxy_come_from_memory(admin, monkeypatch):
    c, now, asked = admin.ctx, time.time(), []
    report = c.db.report
    monkeypatch.setattr(c.db, "report", lambda *a: asked.append(a) or report(*a))
    proxied = admin.ctx.plugins.plugins["usage"]._proxied
    with proxy(admin) as pc:
        assert pc.post("/api/chat", json={"model": "qwen3:8b", "messages": []}).status_code == 200
    # One from before the app started, which only the database knows.
    usage.record(c, ts=now - 100, client="x", source="proxy", endpoint="/api/embed", duration_ms=1000)
    c.started = now - 50
    assert list(proxied(c, now - 20)) == ["/api/chat"] and not asked
    got = proxied(c, now - 200)
    assert asked and got["/api/embed"] == [pytest.approx(now - 99)] and len(got["/api/chat"]) == 1
    # Memory is full: what fell out comes from the database, and nothing comes twice.
    asked.clear()
    monkeypatch.setattr(usage, "PROXY_ENDED", 1)
    usage.record(c, ts=now - 11, client="x", source="proxy", endpoint="/api/generate", duration_ms=1000)
    got = proxied(c, now - 20)
    assert asked and got["/api/generate"] == [pytest.approx(now - 10)] and len(got["/api/chat"]) == 1


def test_restart_does_not_count_the_last_second_twice(admin, tmp_path):
    line = gin(30, "10.0.0.9", "POST", "/api/chat")
    read_log(admin, tmp_path, line)
    admin.ctx.state.pop("usage_seen")  # the app starts again
    read_log(admin, tmp_path, line)
    assert len(rows(admin)) == 1


def test_log_without_an_answer_moves_on(admin, tmp_path, monkeypatch):
    f = tmp_path / "silent"
    f.write_text("#!/bin/sh\nexec sleep 60\n")
    f.chmod(0o755)
    admin.ctx.settings.ollama_log_cmd = str(f)
    monkeypatch.setattr(usage, "LOG_TIMEOUT_S", 0.5)
    start = time.time() - 1000
    admin.ctx.db.set_setting("usage.log_since", start)
    run(admin, admin.ctx.plugins.plugins["usage"].collect, admin.ctx)
    assert 450 < admin.ctx.db.get_setting("usage.log_since") - start < 550


def test_slow_log_keeps_what_was_read(admin, tmp_path, monkeypatch):
    stamp = time.strftime("%Y/%m/%d - %H:%M:%S", time.localtime(time.time() - 30))
    f = tmp_path / "slow-log"
    f.write_text(f"#!/bin/sh\necho '[GIN] {stamp} | 200 | 1s | 10.0.0.9 | POST \"/api/chat\"'\nexec sleep 60\n")
    f.chmod(0o755)
    admin.ctx.settings.ollama_log_cmd = str(f)
    monkeypatch.setattr(usage, "LOG_TIMEOUT_S", 1)
    admin.ctx.db.set_setting("usage.log_since", time.time() - 120)
    t0 = time.time()
    run(admin, admin.ctx.plugins.plugins["usage"].collect, admin.ctx)
    assert time.time() - t0 < 10 and [r["client"] for r in rows(admin)] == ["10.0.0.9"]


def test_proxy_port_in_use_leaves_the_app_running(settings):
    with socket.create_server(("127.0.0.1", 0)) as busy:
        settings.proxy_enabled, settings.proxy_host, settings.proxy_port = True, "127.0.0.1", busy.getsockname()[1]
        app = create_app(settings, start_background=True)
        with TestClient(app, headers={"X-LAI": "1"}) as c:
            c.ctx = app.state.ctx
            assert c.get("/healthz").status_code == 200
            assert setup_admin(c).status_code == 200
            assert c.ctx.state["proxy_error"] == "port_in_use"


# -------------------------------------------------------------------- services --
@pytest.fixture
def quiet(monkeypatch):
    """A machine where nothing runs; tests add what they need."""

    async def none(*a):
        return []

    async def loaded(unit):
        return "loaded"

    monkeypatch.setattr(services, "running_units", none)
    monkeypatch.setattr(services, "unit_loadstate", loaded)
    monkeypatch.setattr(services, "listening_ports", set)


def tidy(admin):
    run(admin, admin.ctx.plugins.plugins["services"].tidy, admin.ctx)
    return {s["name"]: s for s in stored(admin)["services"]}


def test_tidy_keeps_what_is_only_down(admin, quiet, monkeypatch):
    config(admin, "services", services=[{"name": "vLLM", "url": "http://127.0.0.1:8000/v1/models"}])
    assert "vLLM" in tidy(admin)  # port closed

    async def nothing(c, ports):
        return dict.fromkeys(ports)

    monkeypatch.setattr(services, "listening_ports", lambda: {8000})
    monkeypatch.setattr(services, "probe_known", nothing)
    assert "vLLM" in tidy(admin)  # open, but no answer (yet)


def test_tidy_leaves_manual_rows_alone(admin, quiet, monkeypatch):
    async def gone(unit):
        return "not-found"

    row = {"name": "Mine", "url": "http://127.0.0.1:8000/v1/models", "unit": "mine.service", "manual": True}
    config(admin, "services", services=[row])
    monkeypatch.setattr(services, "unit_loadstate", gone)
    assert tidy(admin)["Mine"]["unit"] == "mine.service"


def test_change_only_the_capitals(admin):
    config(admin, "services", services=[{"name": "ollama", "url": "http://127.0.0.1:9/"}, {"name": "Other", "url": ""}])
    assert admin.post("/api/p/services/edit", json={"name": "ollama", "new_name": "OLLAMA"}).status_code == 200
    assert admin.post("/api/p/services/edit", json={"name": "OLLAMA", "new_name": "other"}).status_code == 409


def test_status_after_a_change_is_fresh(admin):
    up = admin.ctx.settings.ollama_url + "/api/version"
    config(admin, "services", services=[{"name": "A", "url": up}])
    look = lambda: {s["name"]: s["up"] for s in admin.get("/api/p/services/status").json()["services"]}  # noqa: E731
    assert look() == {"A": True}
    config(admin, "services", services=[{"name": "B", "url": "http://127.0.0.1:9/"}])
    assert look() == {"B": False}


def test_restore_brings_back_the_whole_service(admin):
    row = {"name": "ComfyUI", "url": "http://127.0.0.1:9/", "unit": "comfyui.service", "client": "comfy"}
    config(admin, "services", services=[row])
    admin.post("/api/p/services/forget", json={"name": "ComfyUI"})
    assert admin.get("/api/p/services/dismissed").json()["dismissed"] == ["ComfyUI"]
    admin.post("/api/p/services/restore", json={"name": "ComfyUI"})
    assert stored(admin)["dismissed"] == []


def test_buttons_only_for_allowed_units(admin, helper_env):
    config(
        admin,
        "services",
        services=[
            {"name": "ComfyUI", "url": "http://127.0.0.1:9/", "unit": "comfyui.service"},
            {"name": "Nginx", "url": "http://127.0.0.1:9/", "unit": "nginx.service"},
        ],
    )
    look = lambda: {s["name"]: s for s in admin.get("/api/p/services/status").json()["services"]}  # noqa: E731
    admin.ctx.settings.helper_socket = "/nonexistent"
    assert not look()["ComfyUI"]["manageable"]
    admin.ctx.settings.helper_socket = helper_env[0].socket
    services.forget_status(admin.ctx)
    s = look()
    assert s["ComfyUI"]["manageable"] and not s["ComfyUI"]["not_allowed"]
    assert not s["Nginx"]["manageable"] and s["Nginx"]["not_allowed"] == "nginx.service"


def test_no_buttons_for_what_the_helper_protects(admin, helper_env):
    names = ("my-orchestrator", "sshd")
    config(admin, "services", services=[{"name": n, "url": "http://127.0.0.1:9/", "unit": f"{n}.service"} for n in names])
    admin.ctx.settings.helper_socket = "/nonexistent"
    assert admin.get("/api/p/services/status").json()["helper"] is False
    admin.ctx.settings.helper_socket = helper_env[0].socket
    services.forget_status(admin.ctx)
    d = admin.get("/api/p/services/status").json()
    assert d["helper"] is True
    for s in d["services"]:
        assert s["protected"] and not s["manageable"] and not s["not_allowed"], s["name"]


def test_edited_service_stays_as_it_is(admin, monkeypatch):
    async def exists(unit):
        return "loaded"

    monkeypatch.setattr(services, "unit_loadstate", exists)
    row = {"name": "Whisper", "url": "http://127.0.0.1:9/", "unit": "my-tts.service", "purpose": "mine", "edited": True}
    config(admin, "services", services=[row])
    for _ in range(2):
        run(admin, admin.ctx.plugins.plugins["services"].tidy, admin.ctx)
    kept = next(s for s in stored(admin)["services"] if s["name"] == "Whisper")
    assert kept["unit"] == "my-tts.service" and kept["purpose"] == "mine"


@pytest.mark.parametrize(("status", "known"), [(200, True), (401, None), (403, None), (404, False), (503, None)])
def test_known_port_that_asks_for_a_key(admin, monkeypatch, status, known):
    async def get(url, **_):
        return httpx.Response(status, text="{}")

    monkeypatch.setattr(admin.ctx.http, "get", get)
    port = next(i["port"] for i in services.CATALOG if i["port"] and i.get("probe", True) and "text" not in i)
    assert run(admin, services.probe_known, admin.ctx, {port})[port] is known


# --------------------------------------------------------- helper and catalog --
def test_helper_survives_a_broken_request(helper_env):
    for raw in (b"\n", b"{\n", b"[]\n"):
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(5)
            s.connect(helper_env[0].socket)
            s.sendall(raw)
            assert json.loads(s.recv(65536))["ok"] is False


def test_failed_reinstall_keeps_the_old_data(helper_env, tmp_path):
    cfg, log = helper_env
    for volumes, down in (("lai-wyoming-piper_data", "down"), ("", "down -v")):
        log.write_text("")
        (tmp_path / "docker").write_text(
            f'#!/bin/sh\necho "$*" >> "{log}"\n[ "$1" = volume ] && {{ echo "{volumes}"; exit 0; }}\n'
            'case "$*" in *" up "*|"compose up"*) exit 1;; esac\nexit 0\n'
        )
        assert not helper.handle(cfg, {"op": "install", "id": "wyoming-piper", "env": {}})["ok"]
        downs = [ln for ln in log.read_text().splitlines() if " down" in f" {ln}"]
        assert downs and downs[-1].endswith(down), downs


def test_settings_of_a_stack_found_on_disk(helper_env):
    cfg, _ = helper_env
    assert helper.handle(cfg, {"op": "install", "id": "wyoming-piper", "env": {"PORT": "10333"}})["ok"]
    assert helper.handle(cfg, {"op": "settings", "id": "wyoming-piper"})["env"]["PORT"] == "10333"


def test_port_alone_is_not_an_installed_service(admin, monkeypatch):
    port = int(admin.ctx.settings.ollama_url.rsplit(":", 1)[1])
    entry = {"kind": "compose", "detect": {"ports": [port], "units": []}, "health": "/not-there"}
    assert not run(admin, catalog.presence, admin.ctx, entry, {port}, {})["running"]
    assert run(admin, catalog.presence, admin.ctx, {**entry, "health": "/api/version"}, {port}, {})["running"]
