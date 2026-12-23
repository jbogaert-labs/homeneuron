"""One test per fixed bug, so that it stays fixed."""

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
