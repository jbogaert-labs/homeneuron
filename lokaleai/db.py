"""SQLite storage: users, sessions, settings, audit log and time series."""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import math
import os
import shutil
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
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
    # 4: the index for "who used this model" without the requests that have no model (everything from Ollama's log).
    """
    DROP INDEX IF EXISTS requests_model;
    CREATE INDEX requests_model ON requests(model, ts, client) WHERE model IS NOT NULL;
    """,
]

SET_SETTING = "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value"
RAW_HOURS = 48  # samples are kept as measured this long; older data only as hourly totals
MIN_FREE = 1024 * 1024  # below this much free space the disk counts as full
PRUNE_ROWS = 5000  # deleted at a time, so the rest of the app never waits long
MAX_CRASHES = 500
MAX_BROWSER_CRASHES = 100  # of those: everyone who is logged in can report them


class DatabaseTooNew(RuntimeError):
    """The database was used by a newer version of the app."""


def statements(sql: str) -> Iterator[str]:
    """The statements in a script. (Splitting on ";" would also cut a text or a trigger in two.)"""
    part = ""
    for piece in sql.split(";"):
        part += piece + ";"
        if sqlite3.complete_statement(part):
            if part.strip(" \n;"):
                yield part.strip()
            part = ""
    if part.strip(" \n;"):
        yield part.strip()


def is_disk_full(exc: BaseException) -> bool:
    """SQLite's "database or disk is full", or the operating system's ENOSPC/EDQUOT."""
    if isinstance(exc, sqlite3.Error):
        return getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
    return isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT)


class DB:
    """owner: this is the app itself, not a command next to it. copy_first: keep a copy when a new version is going to
    change the database (the installer makes its own backup)."""

    def __init__(self, path: Path, owner: bool = False, copy_first: bool = False):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        self.conn = self._connect()
        self._check_version()
        self.conn.executescript(SCHEMA)
        with self._announced(owner):
            migrated = self._migrate(copy_first)
            self._unique_names()
            self._compact(migrated, owner)
        self._file = self.path.open("rb")  # for healthy(); stays open, see there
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
        conn.execute("PRAGMA journal_size_limit=16777216")  # a large clean-up does not leave a large journal behind
        return conn

    @property
    def disk_full(self) -> bool:
        try:
            return shutil.disk_usage(self.path.parent).free < MIN_FREE
        except OSError:
            return False

    def healthy(self) -> bool:
        """Whether the database can be read and is still the file that was opened. SQLite itself keeps working on a
        file that was deleted or replaced, and everything written there would be lost at the next restart.

        The file is opened once and stays open: closing it would also drop the locks that SQLite has on it in this
        process (POSIX locks work that way). Another program that opens the database would then remove the journal
        that is in use here, with everything written after that."""
        self.one("SELECT 1 FROM users LIMIT 1")
        try:
            ours, there = os.fstat(self._file.fileno()), self.path.stat()
            header = os.pread(self._file.fileno(), 16, 0)
        except (OSError, ValueError):
            return False
        return (ours.st_dev, ours.st_ino) == (there.st_dev, there.st_ino) and header == b"SQLite format 3\0"

    def _version(self) -> int:
        return self.conn.execute("PRAGMA user_version").fetchone()[0]

    def _check_version(self) -> None:
        if self._version() > len(MIGRATIONS):
            raise DatabaseTooNew(
                f"{self.path} was used by a newer version of HomeNeuron. Start that version again, or first put back a "
                f"copy from before the update ({self.path.name}.v*.bak next to it, or a backup)."
            )

    @contextlib.contextmanager
    def _announced(self, owner: bool) -> Iterator[None]:
        """The installer waits longer for the first answer while this file is there: one file for all the work of one
        start, so a start that keeps failing is told apart from one that takes long."""
        marker = Path(f"{self.path}.migrating")
        with contextlib.suppress(OSError):
            if owner:  # left behind when an earlier start was killed
                marker.unlink(missing_ok=True)
            if self._version() < len(MIGRATIONS) or (owner and self._mostly_empty()):
                marker.touch()
        try:
            yield
        finally:
            with contextlib.suppress(OSError):
                marker.unlink(missing_ok=True)

    def _migrate(self, copy_first: bool) -> bool:
        if self._version() >= len(MIGRATIONS):
            return False
        if copy_first and self.conn.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            self._copy(self._version())
        for i, sql in enumerate(MIGRATIONS, start=1):
            # The version is read inside the transaction: another process may have done this step just now.
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                if self._version() < i:
                    for stmt in statements(sql):
                        self.conn.execute(stmt)
                    self.conn.execute(f"PRAGMA user_version={i}")
                self.conn.execute("COMMIT")
            except Exception:
                self._rollback()
                raise
        return True

    def _copy(self, version: int) -> None:
        """Keep the database as it was, next to it. One copy: older ones make way."""
        target = Path(f"{self.path}.v{version}.bak")
        part = Path(f"{target}.part")
        try:
            part.unlink(missing_ok=True)
            os.close(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            with contextlib.closing(sqlite3.connect(part)) as dst:
                self.conn.backup(dst)
            part.replace(target)
        except (OSError, sqlite3.Error):
            part.unlink(missing_ok=True)
            raise
        for old in self.path.parent.glob(f"{self.path.name}.v*.bak"):
            if old != target:
                old.unlink(missing_ok=True)
        log.info("database copied to %s before the update", target)

    def _unique_names(self) -> None:
        """User names that differ only in capitals count as the same. Tried at every start: a database from before
        that rule can still hold such a pair."""
        try:
            self.conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_name ON users(username COLLATE NOCASE)")
        except sqlite3.IntegrityError:
            log.warning("two user names differ only in capitals: remove or rename one of them")

    def _mostly_empty(self) -> bool:
        free = self.conn.execute("PRAGMA freelist_count").fetchone()[0]
        return free > 12800 and free > self.conn.execute("PRAGMA page_count").fetchone()[0] / 2

    def _compact(self, migrated: bool, owner: bool) -> None:
        """Give space back: after a migration, or when more than half of a large file is empty."""
        free = self.conn.execute("PRAGMA freelist_count").fetchone()[0]
        if (migrated and free > 1000) or (owner and self._mostly_empty()):
            try:
                self.conn.execute("VACUUM")
            except sqlite3.Error as exc:  # needs room for a second copy; the pages are reused anyway
                log.warning("database not compacted: %s", exc)
            migrated = True
        if migrated:  # both can leave a journal as large as the database
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def close(self) -> None:
        """Closing the last connection also brings the journal into the database."""
        with self._report_lock:
            self.reports.close()
        with self._lock:
            self.conn.close()
        self._file.close()  # last: see healthy()

    def _rollback(self) -> None:
        if self.conn.in_transaction:  # SQLite may have rolled back by itself (e.g. on a full disk)
            self.conn.execute("ROLLBACK")

    def execute(self, sql: str, params: tuple | list = ()) -> sqlite3.Cursor:
        """Run a statement. Read results with one()/all(): cursors are not safe across threads."""
        with self._lock:
            return self.conn.execute(sql, params)

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Everything in the block is stored together, or not at all. Use the connection it gives, not self."""
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except BaseException:
                self._rollback()
                raise

    def executemany(self, sql: str, rows: list) -> None:
        with self.transaction() as tx:
            tx.executemany(sql, rows)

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
        self.execute(SET_SETTING, (key, json.dumps(value)))

    def update_setting(self, key: str, change: Callable[[Any], Any], default: Any = None) -> None:
        """Read, change and store a setting in one go, so two changes at the same time are both kept."""
        with self.transaction() as tx:
            row = tx.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            tx.execute(SET_SETTING, (key, json.dumps(change(json.loads(row["value"]) if row else default))))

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
        with self.transaction() as tx:
            tx.executemany("INSERT OR REPLACE INTO samples(series,ts,value) VALUES(?,?,?)", [(s, ts, v) for s, v in rows])
            tx.executemany(
                "INSERT INTO samples_hourly(series,hour,total,peak,n) VALUES(?,?,?,?,1) ON CONFLICT(series,hour) DO UPDATE "
                "SET total=total+excluded.total, peak=MAX(peak,excluded.peak), n=n+1",
                [(s, hour, v, v) for s, v in rows],
            )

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

    def _delete(self, table: str, where: str, params: tuple) -> None:
        """Delete in small steps with a pause: one large DELETE would hold up the whole app until it is done."""
        sql = f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE {where} LIMIT {PRUNE_ROWS})"
        while self.execute(sql, params).rowcount == PRUNE_ROWS:
            time.sleep(0.02)

    def prune(self, retention_days: int, audit_days: int = 365) -> None:
        # 0 (or less) = keep for ever. Single samples still make way for their hourly totals.
        cutoff = time.time() - retention_days * 86400 if retention_days > 0 else 0
        # The key starts with the series, so clear per series.
        for table, col, before in (
            ("samples", "ts", max(cutoff, time.time() - RAW_HOURS * 3600)),
            ("samples_hourly", "hour", cutoff),
        ):
            for name in self._series_names(table, ""):
                self.execute(f"DELETE FROM {table} WHERE series=? AND {col}<?", (name, before))
        self._delete("requests", "ts < ?", (cutoff,))
        self.execute("DELETE FROM sessions WHERE expires < ?", (time.time(),))
        if audit_days > 0:
            self._delete("audit", "ts < ?", (time.time() - audit_days * 86400,))
        self._delete("crashes", "last_ts < ?", (time.time() - 90 * 86400,))
        self.trim_crashes()

    def trim_crashes(self) -> None:
        for source, limit in (("browser:%", MAX_BROWSER_CRASHES), ("%", MAX_CRASHES)):
            self.execute(
                "DELETE FROM crashes WHERE id IN "
                "(SELECT id FROM crashes WHERE source LIKE ? ORDER BY last_ts DESC, id DESC LIMIT -1 OFFSET ?)",
                (source, limit),
            )
