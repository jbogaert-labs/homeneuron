"""A new install, a full disk, long history: what somebody meets in the first minutes and after months."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time

from fastapi.testclient import TestClient

from lokaleai import auth, helper, qr
from lokaleai.config import Settings
from lokaleai.db import DB, MIGRATIONS, SCHEMA, is_disk_full
from lokaleai.main import create_app
from lokaleai.plugins import catalog, services
from lokaleai.security import totp_now
from tests.conftest import setup_admin

PW = "correct horse battery"


# ------------------------------------------------------------------ two-factor setup --
def begin(client) -> dict:
    return client.post("/api/auth/totp/begin", json={"password": PW}).json()


def test_wrong_code_keeps_the_setup(client):
    setup_admin(client)
    r = begin(client)
    assert r["qr"]["size"] > 20 and r["qr"]["d"].startswith("M") and r["secret"] in r["uri"]
    bad = client.post("/api/auth/totp/confirm", json={"code": "000000"})
    assert (bad.status_code, bad.json()["detail"]) == (400, "invalid_code")
    ok = client.post("/api/auth/totp/confirm", json={"code": totp_now(r["secret"], time.time() - 30)})
    assert ok.status_code == 200


def test_setup_ends_after_five_attempts_or_ten_minutes(client, monkeypatch):
    setup_admin(client)
    secret = begin(client)["secret"]
    codes = [client.post("/api/auth/totp/confirm", json={"code": "000000"}).json()["detail"] for _ in range(5)]
    assert codes == ["invalid_code"] * 4 + ["totp_setup_expired"]
    r = client.post("/api/auth/totp/confirm", json={"code": totp_now(secret, time.time() - 30)})
    assert r.json()["detail"] == "totp_setup_expired"
    auth._FAILS.clear()
    secret = begin(client)["secret"]
    monkeypatch.setattr(auth, "TOTP_SETUP_S", -1)
    r = client.post("/api/auth/totp/confirm", json={"code": totp_now(secret, time.time() - 30)})
    assert r.json()["detail"] == "totp_setup_expired"


def test_qr_structure():
    for text in ("a", "otpauth://totp/Lokale%20AI:admin?secret=" + "A" * 32 + "&issuer=Lokale%20AI", "é" * 200):
        m = qr.matrix(text)
        n = len(m)
        assert (n - 17) % 4 == 0 and all(len(row) == n for row in m)
        for r, c in ((0, 0), (0, n - 7), (n - 7, 0)):  # the three finder patterns
            assert all(m[r][c + i] and m[r + 6][c + i] and m[r + i][c] and m[r + i][c + 6] for i in range(7))
            assert m[r + 3][c + 3] and not m[r + 1][c + 1]


# ------------------------------------------------------------------------- database --
def old_database(path, days: int = 10, users: bool = True) -> None:
    """A database as version 0.5 left it: samples with an id and an index."""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    for i, sql in enumerate(MIGRATIONS[:2], 1):
        for stmt in sql if isinstance(sql, list | tuple) else [sql]:
            conn.executescript(stmt)
        conn.execute(f"PRAGMA user_version={i}")
    now = time.time()
    rows = [("gpu.0.util", now - m * 60, float(m % 100)) for m in range(days * 1440)]
    conn.executemany("INSERT INTO samples(series,ts,value) VALUES(?,?,?)", rows)
    if users:
        conn.execute("INSERT INTO users(username,pw_hash,role,created) VALUES('admin','x','admin',0)")
    conn.commit()
    conn.close()


def test_migration_keeps_history_and_protected_list(tmp_path):
    old_database(tmp_path / "a.db")
    db = DB(tmp_path / "a.db")
    now = time.time()
    assert db.one("SELECT MIN(ts) AS t FROM samples")["t"] > now - 48 * 3600 - 60
    assert db.one("SELECT SUM(n) AS n FROM samples_hourly")["n"] == 14400
    long = db.series("gpu.", now - 10 * 86400, now)["gpu.0.util"]
    assert 100 < len(long) <= 245 and all(30 < avg < 70 for _, avg, _ in long[1:-1])
    assert len(db.series("gpu.", now - 3600, now)["gpu.0.util"]) >= 50
    assert '"pentest"' in db.one("SELECT value FROM settings WHERE key='plugin.services'")["value"]
    db.prune(5)
    assert db.one("SELECT MIN(hour) AS t FROM samples_hourly")["t"] >= now - 5 * 86400 - 3600


def test_new_install_protects_nothing_by_default(tmp_path, admin):
    assert DB(tmp_path / "new.db").one("SELECT value FROM settings WHERE key='plugin.services'") is None
    plugins = {p["id"]: p for p in admin.get("/api/plugins").json()["plugins"]}
    assert plugins["services"]["config"]["protected"] == []


def test_samples_feed_the_hourly_totals(tmp_path):
    db = DB(tmp_path / "b.db")
    for v in (10.0, 20.0, 60.0):
        db.add_samples([("x.y", v)])
        time.sleep(0.01)
    row = db.one("SELECT SUM(total) AS t, MAX(peak) AS p, SUM(n) AS n FROM samples_hourly")
    assert (row["t"], row["p"], row["n"]) == (90.0, 60.0, 3)
    now = time.time()
    assert db.series("x.", now - 7 * 86400, now + 1)["x.y"][-1][2] == 60.0


def test_report_does_not_wait_for_the_writer(tmp_path):
    db = DB(tmp_path / "c.db")
    db.add_samples([("x.y", 1.0)])
    done = threading.Event()
    with db._lock:  # a write is going on
        threading.Thread(target=lambda: (db.series("x.", 0, time.time() + 1), done.set())).start()
        assert done.wait(2)


def test_full_disk_is_a_clear_answer(admin, monkeypatch):
    db = admin.ctx.db
    pages = db.one("PRAGMA page_count")[0]
    db.conn.execute(f"PRAGMA max_page_count={pages}")  # SQLite then reports "database or disk is full"
    last = None
    for i in range(400):
        last = admin.post("/api/plugins/usage/config", json={"names": {f"10.0.{i}.{j}": "x" * 60 for j in range(50)}})
        if last.status_code != 200:
            break
    assert (last.status_code, last.json()) == (507, {"detail": "disk_full"})
    db.conn.execute("PRAGMA max_page_count=1073741823")
    ok = admin.post("/api/plugins/usage/config", json={"names": {"10.0.0.1": "x"}})
    assert ok.status_code == 200  # and it goes on when there is room again
    assert admin.get("/healthz").json()["disk"] == "ok"
    monkeypatch.setattr(DB, "disk_full", property(lambda self: True))
    r = admin.get("/healthz")
    assert r.status_code == 503 and r.json()["disk"] == "full"


def test_disk_full_errors():
    assert is_disk_full(OSError(28, "No space left on device")) and not is_disk_full(OSError(13, "denied"))
    assert not is_disk_full(sqlite3.OperationalError("locked"))


def test_half_a_character_is_refused(client):
    setup_admin(client)
    body = b'{"username":"\\ud800","password":"' + PW.encode() + b'"}'
    r = client.post("/api/auth/login", content=body, headers={"Content-Type": "application/json"})
    assert (r.status_code, r.json()["detail"]) == (422, "invalid_input")


# ------------------------------------------------------------------ catalog and services --
def test_catalog_shows_what_can_be_installed(admin, monkeypatch):
    monkeypatch.setattr(catalog, "listening_ports", lambda: set())
    ids = [i["id"] for i in admin.get("/api/p/catalog/list").json()["items"]]
    assert ids[0] == "ollama" and "open-webui" in ids
    assert not {"aiverslag", "pentest-orchestrator", "modlab-ai-worker"} & set(ids)

    async def active(units):
        return {u: "active" for u in units}

    monkeypatch.setattr(catalog, "units_active", active)
    ids = [i["id"] for i in admin.get("/api/p/catalog/list").json()["items"]]
    assert "aiverslag" in ids and ids.index("aiverslag") > ids.index("open-webui")


def test_speech_defaults_follow_the_language():
    cat = catalog.load_catalog()
    for cid, key, en, nl in (
        ("wyoming-piper", "VOICE", "en_US-", "nl_BE-"),
        ("wyoming-whisper", "LANGUAGE", "en", "nl"),
    ):
        v = next(v for v in cat[cid]["env"] if v["key"] == key)
        assert v["default"].startswith(en) and v["default_nl"].startswith(nl)


def test_install_progress(tmp_path):
    seen = []
    script = tmp_path / "x.sh"
    script.write_text(
        "echo '>>> Downloading Ollama'\n"
        "printf '\\r##   12.0%%'; sleep 0.3; printf '\\r####  57.5%%'; sleep 0.3\necho\necho Done\n"
    )
    th = threading.Thread(target=lambda: seen.append(helper._run_live("t", ["/bin/sh", str(script)], 20)))
    th.start()
    states = []
    while th.is_alive():
        if job := helper.JOBS.get("t"):
            states.append(dict(job))
        time.sleep(0.02)
    assert seen[0]["ok"] and seen[0]["out"].strip().endswith("Done") and "12.0%" not in seen[0]["out"]
    assert {"pct": 12, "line": "Downloading Ollama"} in states
    assert "t" not in helper.JOBS
    assert helper._run_live("t", ["/bin/sh", "-c", "sleep 5"], 0.2)["out"] == "timeout"


def test_one_systemctl_call_for_all_units(tmp_path, monkeypatch):
    log = tmp_path / "log"
    fake = tmp_path / "systemctl"
    fake.write_text(
        f'#!/bin/sh\necho "$*" >> {log}\nshift 2\n'
        'for u in "$@"; do [ "$u" = a.service ] && echo active || echo inactive; done\nexit 3\n'
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    got = asyncio.run(services.units_active({"a.service", "b.service", "--now", ""}))
    assert got == {"a.service": "active", "b.service": "inactive"}
    assert log.read_text().splitlines() == ["is-active -- a.service b.service"]


# ----------------------------------------------------------------------------- settings --
def test_empty_link_is_the_default(monkeypatch):
    monkeypatch.setenv("LAI_BMC_URL", "")
    monkeypatch.setenv("LAI_SPONSOR_URL", "off")
    s = Settings()
    assert s.bmc_url.startswith("https://") and s.sponsor_url == ""


def test_container_flag_and_compression(settings):
    settings.managed_by = "docker"
    app = create_app(settings, start_background=False)
    with TestClient(app, headers={"X-LAI": "1"}) as c:
        c.ctx = app.state.ctx
        setup_admin(c)
        assert c.get("/api/plugins").json()["container"] is True
        r = c.get("/app.js", headers={"Accept-Encoding": "gzip"})
        assert r.headers["content-encoding"] == "gzip"
        # The page itself stays plain, so a reverse proxy can add a stylesheet to it.
        page = c.get("/", headers={"Accept-Encoding": "gzip"})
        assert page.status_code == 200 and "content-encoding" not in page.headers
