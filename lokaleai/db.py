"""SQLite storage: users, sessions, settings, audit log and time series."""

from __future__ import annotations

import errno
import json
import logging
import math
import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("lokaleai.db")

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
    # 3: samples stored once instead of twice (table + index), kept 48 h, with hourly totals for the longer charts.
    # An index for "who used this model". Existing installs keep the protected list that used to be the default.
    """
    CREATE TABLE samples_hourly (
        series TEXT NOT NULL,
        hour INTEGER NOT NULL,
        total REAL NOT NULL,
        peak REAL NOT NULL,
        n INTEGER NOT NULL,
        PRIMARY KEY (series, hour)
    ) WITHOUT ROWID;
    INSERT INTO samples_hourly SELECT series, CAST(ts/3600 AS INTEGER)*3600 AS h, SUM(value), MAX(value), COUNT(*)
        FROM samples GROUP BY series, h;
    CREATE TABLE samples_new (
        series TEXT NOT NULL,
        ts REAL NOT NULL,
        value REAL NOT NULL,
        PRIMARY KEY (series, ts)
    ) WITHOUT ROWID;
    INSERT OR REPLACE INTO samples_new SELECT series, ts, value FROM samples
        WHERE ts > CAST(strftime('%s','now') AS INTEGER) - 172800 ORDER BY series, ts;
    DROP TABLE samples;
    ALTER TABLE samples_new RENAME TO samples;
    CREATE INDEX IF NOT EXISTS requests_model ON requests(model, ts, client);
    INSERT OR IGNORE INTO settings(key, value) SELECT 'plugin.services', '{}' WHERE EXISTS (SELECT 1 FROM users);
    UPDATE settings SET value=json_set(value, '$.protected', json('["pentest", "orchestrator", "ai-verslag", "aiverslag"]'))
        WHERE key='plugin.services' AND json_type(value, '$.protected') IS NULL
    """,
]

RAW_HOURS = 48  # samples are kept as measured this long; older data only as hourly totals
MIN_FREE = 1024 * 1024  # below this much free space the disk counts as full


def is_disk_full(exc: BaseException) -> bool:
    """SQLite's "database or disk is full", or the operating system's ENOSPC/EDQUOT."""
    if isinstance(exc, sqlite3.Error):
        return getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
    return isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT)


class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        self.conn = self._connect()
        self.conn.executescript(SCHEMA)
        self._migrate()
        # Charts and reports read through their own connection: with WAL they never hold up the rest of the app.
        self._report_lock = threading.Lock()
        self.reports = self._connect()
        self.reports.execute("PRAGMA query_only=ON")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        # Safe with WAL: a power cut can cost the last moments, never the database itself.
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    @property
    def disk_full(self) -> bool:
        try:
            return shutil.disk_usage(self.path.parent).free < MIN_FREE
        except OSError:
            return False

    def _migrate(self) -> None:
        start = self.conn.execute("PRAGMA user_version").fetchone()[0]
        version = start
        for i, sql in enumerate(MIGRATIONS[version:], start=version + 1):
            self.conn.execute("BEGIN")
            try:
                for stmt in (x.strip() for x in sql.split(";")):
                    if stmt:
                        self.conn.execute(stmt)
                self.conn.execute(f"PRAGMA user_version={i}")
                self.conn.execute("COMMIT")
            except Exception:
                self._rollback()
                raise
        if start < 3 and self.conn.execute("PRAGMA freelist_count").fetchone()[0] > 1000:
            try:  # give the space of the old samples table back
                self.conn.execute("VACUUM")
            except sqlite3.Error as exc:  # needs room for a second copy; the pages are reused anyway
                log.warning("database not compacted: %s", exc)
        if version > start:  # a migration can leave a journal as large as the database
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def _rollback(self) -> None:
        if self.conn.in_transaction:  # SQLite may have rolled back by itself (e.g. on a full disk)
            self.conn.execute("ROLLBACK")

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
                self._rollback()
                raise

    def report(self, sql: str, params: tuple | list = ()) -> list[sqlite3.Row]:
        """Like all(), for the larger reads behind charts and reports (separate read-only connection)."""
        with self._report_lock:
            return self.reports.execute(sql, params).fetchall()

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
        hour = int(ts // 3600) * 3600
        with self._lock:
            self.conn.execute("BEGIN")
            try:
                self.conn.executemany(
                    "INSERT OR REPLACE INTO samples(series,ts,value) VALUES(?,?,?)", [(s, ts, v) for s, v in rows]
                )
                self.conn.executemany(
                    "INSERT INTO samples_hourly(series,hour,total,peak,n) VALUES(?,?,?,?,1) ON CONFLICT(series,hour) DO UPDATE "
                    "SET total=total+excluded.total, peak=MAX(peak,excluded.peak), n=n+1",
                    [(s, hour, v, v) for s, v in rows],
                )
                self.conn.execute("COMMIT")
            except Exception:
                self._rollback()
                raise

    def series(self, prefix: str, since: float, until: float, buckets: int = 120) -> dict[str, list[list[float]]]:
        """Return {series: [[bucket_ts, avg, max], ...]} for all series starting with prefix.

        Up to 48 hours from the samples themselves, longer ranges from the hourly totals. Each series is looked up
        by its own name, so the key (series, time) is used in full instead of walking over every stored day."""
        step = max((until - since) / max(buckets, 1), 1.0)
        hourly = until - since > RAW_HOURS * 3600
        if hourly:
            step = max(math.ceil(step / 3600), 1) * 3600
            since = since // 3600 * 3600
            table, col = "samples_hourly", "hour"
            avg, peak = "SUM(total)/SUM(n)", "MAX(peak)"
        else:
            table, col, avg, peak = "samples", "ts", "AVG(value)", "MAX(value)"
        out: dict[str, list[list[float]]] = {}
        for name in self._series_names(table, prefix):
            rows = self.report(
                f"SELECT CAST(({col}-?)/? AS INTEGER) AS b, {avg} AS a, {peak} AS m FROM {table} "
                f"WHERE series=? AND {col} BETWEEN ? AND ? GROUP BY b ORDER BY b",
                (since, step, name, since, until),
            )
            if rows:
                out[name] = [[since + r["b"] * step, round(r["a"], 3), round(r["m"], 3)] for r in rows]
        return out

    def _series_names(self, table: str, prefix: str) -> list[str]:
        """The series that start with prefix: one jump through the key per name, not a scan."""
        names: list[str] = []
        row = self.report(f"SELECT MIN(series) AS s FROM {table} WHERE series >= ?", (prefix,))
        while row[0]["s"] is not None and row[0]["s"].startswith(prefix):
            names.append(row[0]["s"])
            row = self.report(f"SELECT MIN(series) AS s FROM {table} WHERE series > ?", (names[-1],))
        return names

    def prune(self, retention_days: int) -> None:
        # 0 (or less) = keep usage and charts for ever. Single samples still make way for their hourly totals.
        cutoff = time.time() - retention_days * 86400 if retention_days > 0 else 0
        # The key starts with the series, so clear per series.
        for table, col, before in (
            ("samples", "ts", max(cutoff, time.time() - RAW_HOURS * 3600)),
            ("samples_hourly", "hour", cutoff),
        ):
            for name in self._series_names(table, ""):
                self.execute(f"DELETE FROM {table} WHERE series=? AND {col}<?", (name, before))
        self.execute("DELETE FROM requests WHERE ts < ?", (cutoff,))
        self.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
        self.execute("DELETE FROM audit WHERE ts < ?", (time.time() - 365 * 86400,))
        self.execute("DELETE FROM crashes WHERE last_ts < ?", (time.time() - 90 * 86400,))
