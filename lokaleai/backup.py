"""lokale-ai backup: everything that is needed to put HomeNeuron back, in one file.

The archive holds the full paths, so unpacking it in / puts everything back (see docs/install.md). On an installed
machine it runs as root, because the settings and the catalog services are only readable for root. The data directory
belongs to the service user and is not trusted: that part is read by a process that runs as that user.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

DEFAULT_DIR = "/var/lib/lokale-ai-backups/daily"
NAME = re.compile(r"lokale-ai-\d{8}-\d{6}\.tar\.gz")


def env_file() -> Path:
    return Path(os.environ.get("LAI_ENV_FILE", "/etc/lokale-ai.env"))


def services_dir() -> Path:
    return Path(os.environ.get("LAI_SERVICES_DIR", "/var/lib/lokale-ai-services"))


def _env(key: str) -> str:
    """A setting from the environment, or else from the settings file."""
    if key in os.environ:
        return os.environ[key].strip()
    try:
        lines = env_file().read_text().splitlines()
    except OSError:
        return ""
    value = next((ln.split("=", 1)[1].strip() for ln in reversed(lines) if ln.startswith(key + "=")), "")
    return value[1:-1] if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'" else value


def _add(tar: tarfile.TarFile, path: Path) -> None:
    """A file or directory under its full path. Only files and directories: no links, sockets or devices."""
    if path.exists() and not path.is_symlink():
        tar.add(path, arcname=str(path).lstrip("/"), filter=lambda m: m if m.isfile() or m.isdir() else None)


def write_data(data: Path, out) -> None:
    """The data directory as a tar stream: the database (a consistent copy, also while the app runs), the key file and
    the external plugins."""
    with tarfile.open(fileobj=out, mode="w|") as tar:
        # Left behind by a run that was killed. A copy that is still being made is newer.
        for old in data.glob(".backup.*"):
            with contextlib.suppress(OSError):
                if time.time() - old.lstat().st_mtime > 3600:
                    old.unlink()
        fd, tmp = tempfile.mkstemp(prefix=".backup.", dir=data)
        os.close(fd)
        try:
            db = data / "lokaleai.db"
            with (
                contextlib.closing(sqlite3.connect(f"{db.absolute().as_uri()}?mode=ro", uri=True)) as src,
                contextlib.closing(sqlite3.connect(tmp)) as dst,
            ):
                src.backup(dst)
                if dst.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                    raise sqlite3.DatabaseError("the database is damaged")
            tar.add(tmp, arcname=str(db).lstrip("/"))
        finally:
            os.unlink(tmp)
        _add(tar, data / "secret.key")
        _add(tar, data / "plugins")


def _copy_data(data: Path, tar: tarfile.TarFile) -> None:
    owner = data.stat()
    who = {"user": owner.st_uid, "group": owner.st_gid, "extra_groups": []} if os.geteuid() == 0 != owner.st_uid else {}
    root = str(data).lstrip("/")
    cmd = [sys.executable, "-m", "lokaleai.backup", str(data)]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, cwd="/", **who) as proc:
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as part:
                for m in part:
                    # What the service user sends is checked: nothing outside its own directory.
                    if not (m.isfile() or m.isdir()) or not m.name.startswith(root + "/") or ".." in Path(m.name).parts:
                        raise ValueError(f"unexpected entry {m.name!r}")
                    tar.addfile(m, part.extractfile(m) if m.isfile() else None)
        except (tarfile.TarError, ValueError, OSError):
            proc.kill()
            raise
    if proc.returncode:
        raise OSError(f"the data directory {data} could not be read")


def make(data: Path, target: Path, keep: int) -> Path:
    if not (data / "lokaleai.db").is_file():
        raise OSError(f"no database at {data / 'lokaleai.db'}")
    if not target.is_dir():
        target.mkdir(parents=True, mode=0o700)
    size = (data / "lokaleai.db").stat().st_size
    for place in (data, target):
        if shutil.disk_usage(place).free < size + 5 * 1024 * 1024:
            raise OSError(f"not enough free space in {place}")
    for old in target.glob(".lokale-ai-*.part"):  # left behind by a run that was killed
        old.unlink(missing_ok=True)
    name = f"lokale-ai-{time.strftime('%Y%m%d-%H%M%S')}.tar.gz"
    part = target / f".{name}.part"
    try:
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # it holds keys
        with os.fdopen(fd, "wb") as raw:
            with tarfile.open(fileobj=raw, mode="w:gz", compresslevel=4) as tar:
                _copy_data(data, tar)
                for path in (env_file(), Path("/etc/lokale-ai"), services_dir()):
                    if os.access(path, os.R_OK):
                        _add(tar, path)
            raw.flush()
            os.fsync(raw.fileno())
        part.rename(target / name)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    if keep > 0:
        for old in sorted(p for p in target.iterdir() if NAME.fullmatch(p.name))[:-keep]:
            old.unlink(missing_ok=True)
    return target / name


def cli(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="lokale-ai backup",
        description="Back up the database, settings, keys, external plugins and catalog services to one file.",
    )
    ap.add_argument("directory", nargs="?", help=f"where to put it (default: LAI_BACKUP_DIR, or {DEFAULT_DIR})")
    ap.add_argument("--keep", type=int, default=7, help="how many to keep there (default 7, 0 = all)")
    ap.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)  # by the daily timer
    a = ap.parse_args(argv)
    chosen = _env("LAI_BACKUP_DIR")
    if a.scheduled and chosen.lower() in ("off", "none", "false", "0"):
        print("Daily backup is off (LAI_BACKUP_DIR).")
        return 0
    if chosen.lower() in ("off", "none", "false", "0"):
        chosen = ""
    data = Path(_env("LAI_DATA_DIR") or ("/var/lib/lokale-ai" if env_file().is_file() else "./data")).absolute()
    try:
        made = make(data, Path(a.directory or chosen or DEFAULT_DIR).absolute(), a.keep)
    except (OSError, ValueError, sqlite3.Error, tarfile.TarError) as exc:
        print(f"Backup failed: {exc}", file=sys.stderr)
        return 1
    print(f"Backup: {made}")
    return 0


if __name__ == "__main__":
    write_data(Path(sys.argv[1]), sys.stdout.buffer)
