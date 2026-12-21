"""SQLite storage: users, sessions, settings, audit log and time series."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    pw_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'viewer',
    totp_secret TEXT,
    totp_enabled INTEGER NOT NULL DEFAULT 0,
    oidc_sub TEXT UNIQUE,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    expires REAL NOT NULL,
    mfa_ok INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    username TEXT,
    action TEXT NOT NULL,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS samples (
    ts REAL NOT NULL,
    series TEXT NOT NULL,
    value REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS samples_series_ts ON samples(series, ts);
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    client TEXT NOT NULL,
    source TEXT NOT NULL,
    model TEXT,
    endpoint TEXT,
    status INTEGER,
    duration_ms REAL,
    prompt_tokens INTEGER,
    completion_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS requests_ts ON requests(ts);
"""

# Schema changes after the first version, applied once in order (PRAGMA user_version).
MIGRATIONS: list[str] = [
    # 1: TOTP replay protection, hashed session tokens (old sessions are dropped), crash reports, indexes.
    """
    ALTER TABLE users ADD COLUMN totp_last INTEGER NOT NULL DEFAULT 0;
    DELETE FROM sessions;
    CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);
    CREATE INDEX IF NOT EXISTS audit_ts ON audit(ts);
    CREATE INDEX IF NOT EXISTS requests_client ON requests(client, ts);
    CREATE TABLE IF NOT EXISTS crashes (
        id INTEGER PRIMARY KEY,
        first_ts REAL NOT NULL,
        last_ts REAL NOT NULL,
        count INTEGER NOT NULL DEFAULT 1,
        fingerprint TEXT UNIQUE NOT NULL,
        source TEXT NOT NULL,
        message TEXT NOT NULL,
        detail TEXT,
        version TEXT
    );
    """,
    # 2: forced password change (first admin from the installer, or a password set by someone else).
    """
    ALTER TABLE users ADD COLUMN must_change_pw INTEGER NOT NULL DEFAULT 0;
    """,
]


class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
            self.conn.execute("BEGIN")
            try:
                for stmt in (x.strip() for x in sql.split(";")):
                    if stmt:
                        self.conn.execute(stmt)
                self.conn.execute(f"PRAGMA user_version={i}")
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def execute(self, sql: str, params: tuple | list = ()) -> sqlite3.Cursor:
        """Run a statement. Read results with one()/all(): cursors are not safe across threads."""
        with self._lock:
            return self.conn.execute(sql, params)

    def executemany(self, sql: str, rows: list) -> None:
        with self._lock:
            self.conn.execute("BEGIN")
            try:
                self.conn.executemany(sql, rows)
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def one(self, sql: str, params: tuple | list = ()) -> sqlite3.Row | None:
        with self._lock:
            return self.conn.execute(sql, params).fetchone()

    def all(self, sql: str, params: tuple | list = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    # settings -------------------------------------------------------------
    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        if row is None:
            return default
        return json.loads(row["value"])

    def set_setting(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )

    # audit ----------------------------------------------------------------
    def audit(self, username: str | None, action: str, detail: Any = None) -> None:
        self.execute(
            "INSERT INTO audit(ts,username,action,detail) VALUES(?,?,?,?)",
            (time.time(), username, action, json.dumps(detail) if detail is not None else None),
        )

    # time series ----------------------------------------------------------
    def add_samples(self, rows: list[tuple[str, float]], ts: float | None = None) -> None:
        ts = ts or time.time()
        self.executemany("INSERT INTO samples(ts,series,value) VALUES(?,?,?)", [(ts, s, v) for s, v in rows])

    def series(self, prefix: str, since: float, until: float, buckets: int = 120) -> dict[str, list[list[float]]]:
        """Return {series: [[bucket_ts, avg, max], ...]} for all series starting with prefix."""
        step = max((until - since) / max(buckets, 1), 1.0)
        rows = self.all(
            "SELECT series, CAST((ts-?)/? AS INTEGER) AS b, AVG(value) AS a, MAX(value) AS m "
            "FROM samples WHERE series >= ? AND series < ? AND ts BETWEEN ? AND ? "
            "GROUP BY series, b ORDER BY series, b",
            (since, step, prefix, prefix + "￿", since, until),
        )
        out: dict[str, list[list[float]]] = {}
        for r in rows:
            out.setdefault(r["series"], []).append([since + r["b"] * step, round(r["a"], 3), round(r["m"], 3)])
        return out

    def prune(self, retention_days: int) -> None:
        cutoff = time.time() - retention_days * 86400
        self.execute("DELETE FROM samples WHERE ts < ?", (cutoff,))
        self.execute("DELETE FROM requests WHERE ts < ?", (cutoff,))
        self.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
        self.execute("DELETE FROM audit WHERE ts < ?", (time.time() - 365 * 86400,))
        self.execute("DELETE FROM crashes WHERE last_ts < ?", (time.time() - 90 * 86400,))
