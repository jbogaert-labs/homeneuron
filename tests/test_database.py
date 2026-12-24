"""The database: two processes at once, updates and going back, clean-up, health, and backup and restore."""

import copy
import os
import sqlite3
import subprocess
import sys
import tarfile
import threading
import time

import pytest
from fastapi.testclient import TestClient

from lokaleai import auth, backup, crash
from lokaleai import db as dbmod
from lokaleai.context import User
from lokaleai.db import DB, MIGRATIONS, SCHEMA, DatabaseTooNew, statements
from lokaleai.main import create_app, hold_data_dir
from lokaleai.plugins import usage
from lokaleai.security import totp_now


def older(path, version=2, users=("admin",)):
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    for i, sql in enumerate(MIGRATIONS[:version], 1):
        conn.executescript(sql)
        conn.execute(f"PRAGMA user_version={i}")
    conn.executemany("INSERT INTO users(username,pw_hash,role,created) VALUES(?,'x','admin',0)", [(u,) for u in users])
    conn.commit()
    conn.close()


def together(*calls):
    """Run the calls at the same moment. Returns their results, or the exceptions."""
    gate, out = threading.Barrier(len(calls)), [None] * len(calls)

    def go(i, call):
        gate.wait()
        try:
            out[i] = call()
        except Exception as exc:  # noqa: BLE001
            out[i] = exc

    threads = [threading.Thread(target=go, args=x) for x in enumerate(calls)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return out


# ------------------------------------------------------------------ start and update --
def test_two_starts_at_once_migrate_once(tmp_path):
    for n in range(5):
        older(tmp_path / f"{n}.db")
        done = together(*[lambda n=n: DB(tmp_path / f"{n}.db")] * 3)
        assert all(isinstance(d, DB) for d in done), done
        assert done[0].one("PRAGMA user_version")[0] == len(MIGRATIONS)


def test_one_app_per_data_directory(tmp_path):
    first = hold_data_dir(tmp_path)
    assert first and hold_data_dir(tmp_path, wait=0) is None
    first.close()
    assert hold_data_dir(tmp_path, wait=0)


def test_older_version_refuses_a_newer_database(tmp_path):
    db = DB(tmp_path / "a.db")
    db.execute(f"PRAGMA user_version={len(MIGRATIONS) + 1}")
    db.close()
    with pytest.raises(DatabaseTooNew):
        DB(tmp_path / "a.db")


def test_copy_before_an_update(tmp_path):
    older(tmp_path / "a.db")
    (tmp_path / "a.db.v1.bak").write_text("from an earlier update")
    DB(tmp_path / "a.db", copy_first=True).close()
    assert [p.name for p in tmp_path.glob("*.bak*")] == ["a.db.v2.bak"]
    assert (tmp_path / "a.db.v2.bak").stat().st_mode & 0o777 == 0o600
    assert sqlite3.connect(tmp_path / "a.db.v2.bak").execute("PRAGMA user_version").fetchone()[0] == 2
    assert not (tmp_path / "a.db.migrating").exists()
    DB(tmp_path / "new.db", copy_first=True)  # nothing to keep in a new one
    assert not list(tmp_path.glob("new.db.*bak"))


def test_statements_are_not_cut_in_a_text_or_trigger():
    sql = "INSERT INTO t VALUES('a;b'); CREATE TRIGGER x AFTER INSERT ON t BEGIN DELETE FROM u; DELETE FROM v; END; SELECT 1"
    assert len(list(statements(sql))) == 3


def test_an_update_leaves_no_large_journal(tmp_path):
    older(tmp_path / "a.db")
    conn = sqlite3.connect(tmp_path / "a.db")
    now = time.time()
    conn.executemany("INSERT INTO samples VALUES(?,'x.y',1)", ((now - i,) for i in range(200_000)))
    conn.commit()
    conn.close()
    DB(tmp_path / "a.db")
    assert (tmp_path / "a.db-wal").stat().st_size < 100_000


def test_the_installer_can_see_all_of_the_work_on_the_database(tmp_path, monkeypatch):
    path, marker, seen = tmp_path / "a.db", tmp_path / "a.db.migrating", []
    older(path)
    real = DB._compact
    monkeypatch.setattr(DB, "_compact", lambda self, *a: (seen.append(marker.exists()), real(self, *a))[1])
    DB(path, owner=True).close()  # also while it gives space back after the migration
    assert seen == [True] and not marker.exists()
    marker.touch()  # left behind by a start that was killed
    DB(path, owner=True).close()
    assert seen == [True, False] and not marker.exists()


def test_space_comes_back_at_the_next_start(tmp_path, monkeypatch):
    db = DB(tmp_path / "a.db")
    db.executemany("INSERT INTO audit(ts,action,detail) VALUES(?,'x',?)", [(1.0, "y" * 1000)] * 60_000)
    db.prune(30)
    db.close()
    before = (tmp_path / "a.db").stat().st_size
    DB(tmp_path / "a.db", owner=True).close()
    assert before > 50_000_000 and (tmp_path / "a.db").stat().st_size < 1_000_000


# ----------------------------------------------------------------------------- health --
def test_health_sees_a_missing_replaced_or_broken_database(admin):
    path = admin.ctx.db.path
    assert admin.get("/healthz").status_code == 200
    path.rename(path.with_suffix(".away"))
    assert admin.get("/healthz").json()["db"] is False
    path.write_bytes(path.with_suffix(".away").read_bytes())  # a restored copy: the app still writes in the old file
    assert admin.get("/healthz").status_code == 503
    path.with_suffix(".away").replace(path)
    assert admin.get("/healthz").status_code == 200
    with path.open("r+b") as f:
        f.write(b"\0" * 4096)
    assert admin.get("/healthz").status_code == 503


def test_health_check_keeps_the_locks_on_the_database(tmp_path):
    """Without them another program that closes the database removes the journal that the app still writes to.
    Checked from another process: locks do not count within one."""
    db = DB(tmp_path / "a.db")
    assert db.healthy()
    db.one("SELECT 1 FROM users")
    code = (
        "import fcntl, sys\n"
        "f = open(sys.argv[1], 'r+b')\n"
        "try: fcntl.lockf(f, fcntl.LOCK_EX | fcntl.LOCK_NB, 510, 0x40000002)\n"  # the bytes of SQLite's shared lock
        "except OSError: print('locked')\n"
    )
    out = subprocess.run([sys.executable, "-c", code, str(tmp_path / "a.db")], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "locked"
    # The same with a real command next to the app: what is written after it is still there.
    code = (
        "import sqlite3, sys\n"
        "c = sqlite3.connect(sys.argv[1])\n"
        "print(c.execute('SELECT COUNT(*) FROM settings').fetchone()[0])\n"
        "c.close()\n"
    )
    for n in range(2):
        out = subprocess.run([sys.executable, "-c", code, str(tmp_path / "a.db")], capture_output=True, text=True, check=True)
        assert out.stdout.strip() == str(n)
        db.set_setting(f"later{n}", 1)


# --------------------------------------------------------------------------- clean-up --
def test_clean_up_goes_in_small_steps(admin, monkeypatch):
    db = admin.ctx.db
    monkeypatch.setattr(dbmod, "PRUNE_ROWS", 100)
    now, old = time.time(), time.time() - 400 * 86400
    db.executemany("INSERT INTO requests(ts,client,source) VALUES(?,'c','log')", [(old,)] * 1050 + [(now,)] * 7)
    db.executemany("INSERT INTO audit(ts,action) VALUES(?,'old')", [(old,)] * 250)
    steps, real = [], db.execute
    monkeypatch.setattr(db, "execute", lambda sql, p=(): (steps.append(sql), real(sql, p))[1])
    db.prune(30, 0)
    assert db.one("SELECT COUNT(*) FROM requests")[0] == 7
    assert sum("FROM requests" in s for s in steps) == 11
    assert db.one("SELECT COUNT(*) FROM audit WHERE action='old'")[0] == 250  # 0 = for ever
    db.prune(30)
    assert db.one("SELECT COUNT(*) FROM audit WHERE action='old'")[0] == 0


def test_crash_log_groups_and_has_a_limit(admin, monkeypatch):
    c = admin.ctx
    for i in range(20):
        crash.record(c, f"api:GET /api/x/{i}", f"item {i} at 0x7f{i:04x} not found")
    assert [r["count"] for r in c.db.all("SELECT count FROM crashes")] == [20]
    monkeypatch.setattr(dbmod, "MAX_CRASHES", 5)
    for word in "abcdefghij":
        assert crash.record(c, "browser:x", f"error {word}")
    assert [r["message"][-1] for r in c.db.all("SELECT message FROM crashes ORDER BY id")] == list("fghij")


def test_errors_of_the_app_stay_next_to_those_of_browsers(admin, monkeypatch):
    """Everyone who is logged in can report errors of the browser."""
    c = admin.ctx
    monkeypatch.setattr(dbmod, "MAX_CRASHES", 5)
    monkeypatch.setattr(dbmod, "MAX_BROWSER_CRASHES", 2, raising=False)
    for source, words in (("api:GET /x", "abc"), ("browser:x", "defghij")):
        for word in words:
            crash.record(c, source, f"error {word}")
    assert [r["message"][-1] for r in c.db.all("SELECT message FROM crashes ORDER BY id")] == list("abcij")


# ----------------------------------------------------------------- at the same moment --
def test_log_lines_and_position_are_stored_together(admin):
    c = admin.ctx

    def stored():
        count = c.db.one("SELECT COUNT(*) FROM requests")[0]
        return count, c.db.get_setting("usage.log_since"), c.db.get_setting("usage.log_last")

    row = {"ts": 1.0, "client": "x", "source": "log"}
    with pytest.raises(sqlite3.IntegrityError):
        usage.record_many(c, [row, {"ts": 2.0}], (2.0, ["line"]))
    assert stored() == (0, None, None)
    usage.record_many(c, [row], (2.0, ["line"]))
    assert stored() == (1, 2.0, ["line"])
    usage.record_many(c, [row])  # the proxy: does not touch the position
    assert stored() == (2, 2.0, ["line"])


def test_two_plugins_switched_at_once(admin):
    c = admin.ctx
    for _ in range(100):
        c.db.set_setting("plugins.enabled", {})
        together(lambda: c.plugins.set_enabled("gpu", False), lambda: c.plugins.set_enabled("usage", False))
        assert c.db.get_setting("plugins.enabled") == {"gpu": False, "usage": False}


def test_same_user_name_at_once(admin):
    me = User(1, "admin", "admin", True, False, True)
    new = [auth.NewUserIn(username=n, password="long enough pw", role="viewer") for n in ("Jan", "jan")]
    done = together(*[lambda b=b: auth.add_user(b, me, admin.ctx) for b in new])
    assert sorted(getattr(d, "status_code", 200) for d in done) == [200, 409]


def test_names_from_before_the_rule_do_not_stop_the_app(tmp_path):
    older(tmp_path / "a.db", users=("Jan", "jan"))
    db = DB(tmp_path / "a.db")
    db.execute("DELETE FROM users WHERE username='Jan'")
    db.close()
    with pytest.raises(sqlite3.IntegrityError):
        DB(tmp_path / "a.db").execute("INSERT INTO users(username,pw_hash,role,created) VALUES('JAN','x','viewer',0)")


# ----------------------------------------------------------------------------- queries --
def test_queries_use_the_right_index(admin):
    def plan(sql):
        return " ".join(r[3] for r in admin.ctx.db.all("EXPLAIN QUERY PLAN " + sql))

    assert "requests_model" in plan("SELECT client, ts FROM requests WHERE model='m' ORDER BY ts DESC LIMIT 1")
    assert "requests_ts" in plan("SELECT client, COUNT(*) FROM requests WHERE ts>5 GROUP BY +client")
    assert "SCAN" not in plan("SELECT * FROM users WHERE username='x' COLLATE NOCASE")


def test_hour_that_comes_twice(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Brussels")
    time.tzset()
    try:
        first = 1792886400  # 25/10/2026 02:00 summer time; 02:00 winter time is an hour later
        at, seen = first - 60, []
        for clock in ("01:59:59", "02:00:00", "02:59:59", "02:00:00", "02:30:00", "03:00:00"):
            at = usage.parse_gin(f'[GIN] 2026/10/25 - {clock} | 200 | 1s | 10.0.0.1 | POST "/api/chat"', at)["ts"]
            seen.append(at - first)
        assert seen == [-1, 0, 3599, 3600, 5400, 7200]
        assert usage.parse_gin('[GIN] 2026/03/29 - 02:30:00 | 200 | 1s | 10.0.0.1 | POST "/api/chat"')
    finally:
        monkeypatch.undo()
        time.tzset()


# ------------------------------------------------------------------- backup and restore --
def test_backup_while_running_and_restore_elsewhere(admin, settings, tmp_path, monkeypatch, capsys):
    c, stop = admin.ctx, threading.Event()
    env = tmp_path / "app.env"
    env.write_text("LAI_PORT=8095\n")
    monkeypatch.setenv("LAI_ENV_FILE", str(env))
    monkeypatch.setenv("LAI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LAI_SERVICES_DIR", str(tmp_path / "none"))
    (tmp_path / "plugins" / "demo").mkdir(parents=True)
    (tmp_path / "plugins" / "demo" / "plugin.py").write_text("PLUGIN = None")
    os.symlink("/etc/passwd", tmp_path / "plugins" / "demo" / "link")

    def write():
        while not stop.is_set():
            c.db.add_samples([("a.b", 1.0)])

    writer = threading.Thread(target=write)
    writer.start()
    try:
        assert backup.cli([str(tmp_path / "out")]) == 0
    finally:
        stop.set()
        writer.join()
    made = next((tmp_path / "out").glob("lokale-ai-*.tar.gz"))
    assert made.stat().st_mode & 0o777 == 0o600 and str(made) in capsys.readouterr().out
    assert not list(tmp_path.glob(".backup.*"))
    root = tmp_path / "elsewhere"
    with tarfile.open(made) as tar:
        assert not any("link" in n for n in tar.getnames())
        tar.extractall(root, filter="data")
    data = root / str(tmp_path).lstrip("/")
    assert (data / "app.env").read_text() == env.read_text() and (data / "plugins/demo/plugin.py").is_file()

    for key, answer in ((True, 200), (False, 409)):
        if not key:
            (data / "secret.key").unlink()
        new = copy.copy(settings)
        new.data_dir = data
        with TestClient(create_app(new, start_background=False), headers={"X-LAI": "1"}) as client:
            who = {"username": "admin", "password": "correct horse battery"}
            assert client.post("/api/auth/login", json=who).json() == {"mfa_required": True}
            assert client.post("/api/auth/mfa", json={"code": totp_now(admin.totp_secret)}).status_code == answer


def test_backup_keeps_the_newest_and_can_be_off(admin, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LAI_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setenv("LAI_DATA_DIR", str(tmp_path))
    out = tmp_path / "out"
    out.mkdir()
    for day in range(1, 5):
        (out / f"lokale-ai-2026010{day}-000000.tar.gz").touch()
    (out / "mine.tar.gz").touch()
    for name, age in ((".backup.abcd1234", 7200), (".backup.busy5678", 0)):  # of a killed run, and of one that runs now
        (tmp_path / name).touch()
        os.utime(tmp_path / name, (time.time() - age,) * 2)
    assert backup.cli([str(out), "--keep", "2"]) == 0
    names = sorted(p.name for p in out.iterdir())
    assert [p.name for p in tmp_path.glob(".backup.*")] == [".backup.busy5678"]
    assert len(names) == 3 and names[0] == "lokale-ai-20260104-000000.tar.gz" and "mine.tar.gz" in names
    monkeypatch.setenv("LAI_BACKUP_DIR", "off")
    assert backup.cli(["--scheduled"]) == 0 and "off" in capsys.readouterr().out
    admin.ctx.db.path.rename(tmp_path / "gone")
    assert backup.cli([str(out)]) == 1 and "no database" in capsys.readouterr().err
