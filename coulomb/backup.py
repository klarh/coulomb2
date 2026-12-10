"""A server's data as one file, and back (`coulomb-serve backup`, `restore`).

What's copied is what the server keeps and can't make again: its key, its
store (the sites it hosts, invites, moderation), and the web front end's
accounts, each as it is on disk: sealed things stay sealed, so nobody's
password or key is needed, and an account whose keys live only in its
browser moves too. Left out: sign-in sessions (everyone signs in again),
and what aggregation read (it reads it again).

The store carries a data format (`DATA_FORMAT`), checked when a server
starts and when a backup is restored: a version that can't read it
refuses. Accounts carry their own (coulomb_app.archive.ACCOUNT_FORMAT): a
newer version restores an older one's accounts as they are, and each
moves to the new version when its owner next signs in (coulomb_app.web_move).

The server must be stopped: it holds `<key>.lock` while it runs, and backup
and restore take it too. A backup holds the server's key and everything
its accounts keep: keep it as you'd keep the server's disk.
"""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath

DATA_FORMAT = "coulomb-data@1"
BACKUP_FORMAT = "coulomb-backup@1"
MANIFEST = "coulomb-backup.json"
SKIP_DIRS = {"_sessions"}  # (in the web front end's folder)
SKIP_SUFFIXES = ("-wal", "-shm", "-journal", ".lock")


class BackupError(Exception):
    pass


# --- the data format -----------------------------------------------------------------------


def check_format(kv):
    """Stamp a new store with this version's data format; refuse one made by
    a version whose data this one can't read."""
    got = kv.get("server", "data_format")
    if got is None:
        kv.put("server", "data_format", DATA_FORMAT.encode())
        return
    if got.decode() != DATA_FORMAT:
        raise BackupError(f"this server's data is {got.decode()}, which this version of coulomb (reading "
                          f"{DATA_FORMAT}) can't read: run the version that made it, or move its accounts "
                          "with archives (coulomb-serve export-archives)")


# --- the server's lock ---------------------------------------------------------------------


class Lock:
    """`<key>.lock`, held while the server runs (and by backup and restore)."""

    def __init__(self, key_path):
        self.path = Path(str(key_path) + ".lock")
        self._f = None

    def take(self, what: str = ""):
        import fcntl

        self.path.parent.mkdir(parents=True, exist_ok=True)
        f = open(self.path, "a+")  # noqa: SIM115 -- held until release
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.close()
            raise BackupError((f"{what}: " if what else "") + "the server is running (stop it first)") from None
        self._f = f
        return self

    def release(self):
        if self._f is not None:
            self._f.close()
            self._f = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


# --- what's copied -------------------------------------------------------------------------


def parts(key: str, store: str, web: str | None) -> dict[str, Path]:
    """{name in the backup: where it is}: the key, the store (a SQLite
    file), and the web front end's folder."""
    if store in ("memory:", "none", "") or ("://" in store and not store.startswith("sqlite:///")):
        raise BackupError("only a SQLite store can be backed up this way (with Postgres, back up the database "
                          "and copy the key and the web folder)")
    out = {"service.key": Path(key), "state.db": Path(store.removeprefix("sqlite:///"))}
    if web:
        out["web"] = Path(web)
    return out


def _files(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not (Path(dirpath) == root and d in SKIP_DIRS))
        for f in sorted(filenames):
            if not f.endswith(SKIP_SUFFIXES):
                yield Path(dirpath) / f


def _is_sqlite(p: Path) -> bool:
    try:
        with open(p, "rb") as f:
            return f.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False


def _add(tar: tarfile.TarFile, src: Path, name: str, tmp: Path):
    if _is_sqlite(src):  # (a consistent copy, whatever its write-ahead log holds)
        copy = tmp / "db"
        copy.unlink(missing_ok=True)
        a, b = sqlite3.connect(src), sqlite3.connect(copy)
        try:
            a.backup(b)
        finally:
            b.close()
            a.close()
        src = copy
    info = tar.gettarinfo(str(src), arcname=name)
    info.uid = info.gid = 0
    info.uname = info.gname = ""
    info.mode = 0o600
    with open(src, "rb") as f:
        tar.addfile(info, f)


def backup(where: dict[str, Path], out: Path, by: str) -> dict:
    """Write the backup to `out` (mode 600; never over a file). Returns its manifest."""
    out = Path(out)
    for name, p in where.items():
        if not p.exists():
            raise BackupError(f"{name}: {p} isn't there")
    manifest = {"format": BACKUP_FORMAT, "data_format": DATA_FORMAT, "made": int(time.time() * 1000), "by": by,
                "parts": sorted(where)}
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    files = 0
    try:
        with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar, \
                tempfile.TemporaryDirectory() as tmp:
            data = json.dumps(manifest, indent=1).encode()
            info = tarfile.TarInfo(MANIFEST)
            info.size, info.mode, info.mtime = len(data), 0o600, int(time.time())
            tar.addfile(info, io.BytesIO(data))
            for name, p in sorted(where.items()):
                if p.is_dir():
                    for f in _files(p):
                        _add(tar, f, f"{name}/{f.relative_to(p).as_posix()}", Path(tmp))
                        files += 1
                else:
                    _add(tar, p, name, Path(tmp))
                    files += 1
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    return {**manifest, "files": files}


def restore(src: Path, where: dict[str, Path]) -> dict:
    """Put a backup's parts where `where` says (each must not exist yet, or be
    an empty folder). Returns its manifest."""
    with tarfile.open(src, mode="r:gz") as tar:
        try:
            manifest = json.load(tar.extractfile(MANIFEST))
        except (KeyError, ValueError, TypeError):
            raise BackupError("not a coulomb backup") from None
        if manifest.get("format") != BACKUP_FORMAT:
            raise BackupError(f"not a {BACKUP_FORMAT} ({manifest.get('format')!r})")
        if manifest.get("data_format") != DATA_FORMAT:
            raise BackupError(f"this backup's data is {manifest.get('data_format')}, which this version of coulomb "
                              f"(reading {DATA_FORMAT}) can't read: restore it with the version that made it, "
                              "and move its accounts with archives")
        missing = set(manifest.get("parts") or []) - set(where)
        if missing:
            raise BackupError(f"nowhere given for {', '.join(sorted(missing))}")
        for name in manifest["parts"]:
            p = where[name]
            if p.exists() and not (p.is_dir() and not any(p.iterdir())):
                raise BackupError(f"{name}: {p} is there already (restore into a new place)")
        for m in tar.getmembers():
            if m.name == MANIFEST:
                continue
            path = PurePosixPath(m.name)
            if not m.isfile() or path.is_absolute() or ".." in path.parts:
                raise BackupError(f"a member that can't be restored: {m.name!r}")
            top, rest = path.parts[0], path.parts[1:]
            if top not in manifest["parts"]:
                raise BackupError(f"a member outside its parts: {m.name!r}")
            dest = where[top].joinpath(*rest) if rest else where[top]
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f, tar.extractfile(m) as data:
                while chunk := data.read(1 << 20):
                    f.write(chunk)
    return manifest
