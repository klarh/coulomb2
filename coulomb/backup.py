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
and restore take it too -- unless the backup is live (`backup --live`,
`live=True`), made while the server runs:

- The store and every other SQLite database: SQLite's backup, a moment's
  copy (the store before the accounts: an account is never behind it).
- A repository's folder (`Repo`: index.sqlite, files/, cache/): its files
  are written before the index that names them, inside the index's write
  transaction. The backup takes that write lock for a moment (writers wait)
  and copies the index and what changes in place (heads, identity, the pack
  catalog, the store's state in cache/, writer.cbor): with no transaction
  under way, together they're what a crash at that moment would leave
  (writer.cbor never behind the index: a commit is signed before the index
  has it; nor ahead of what's kept, or the next commit would leave a gap).
  Then, unhurried, the content-addressed files that were there then (not
  newer ones: the index doesn't know them). What it left at home since the
  store was copied (published, then dropped here: `Store.leave_at_home`)
  comes from the host into the backup with it. An object erased
  meanwhile is marked not held in the copy. What it sent its site after
  the store was copied is journaled again in the copy: restored, its next
  publish sends just that. Memos (cache/memo) are left out: they're made
  again.
- Items (private/items.sqlite and items/, the private tier's truth): under
  their write lock, whole.
- The rest (keys, settings) is each written whole, and copied as it is.

Writes to the bucket wait in a spool on the server's disk until they're
uploaded (`coulomb.spool`): the spool is in the backup too, after the store
that names it. Restored with a bucket, what's in it is uploaded there; with
none, it goes into the store.

Shallow and deep: a server with its sites in a bucket (S3, R2, B2) keeps
their files only there -- its accounts don't keep a second copy of what
they've published (`Store.leave_at_home`) -- so a backup holds the store
and the accounts, and the bucket is what keeps the sites. That's a
shallow backup, enough when the bucket is trusted to keep them (versioned,
or copied elsewhere). A deep backup (`backup --deep`, `sites=`) holds every
site's files from the bucket too, and restores them into the bucket the
server then uses, or into its store when it has none. Without a bucket the
sites are in the store: every backup holds them.

A backup holds the server's key and everything its accounts keep: keep it
as you'd keep the server's disk.
"""

from __future__ import annotations

import io
import json
import os
import shutil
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


def check_format(kv) -> bool:
    """Stamp a new store with this version's data format; refuse one made by
    a version whose data this one can't read. True: the store is new.
    (Changes within a format are upgrade steps: coulomb.upgrade.)"""
    got = kv.get("server", "data_format")
    if got is None:
        return kv.add("server", "data_format", DATA_FORMAT.encode()) or check_format(kv)
    if got.decode() != DATA_FORMAT:
        raise BackupError(f"this server's data is {got.decode()}, which this version of coulomb (reading "
                          f"{DATA_FORMAT}) can't read: run the version that made it, or move its accounts "
                          "with archives (coulomb-serve export-archives)")
    return False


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


def parts(key: str, store: str, web: str | None, spool: str | None = None) -> dict[str, Path]:
    """{name in the backup: where it is}: the key, the store (a SQLite
    file), the web front end's folder, and the spool of writes to the
    sites' bucket not uploaded yet (`coulomb.spool`)."""
    if store in ("memory:", "none", "") or ("://" in store and not store.startswith("sqlite:///")):
        raise BackupError("only a SQLite store can be backed up this way (with Postgres, back up the database "
                          "and copy the key and the web folder)")
    out = {"service.key": Path(key), "state.db": Path(store.removeprefix("sqlite:///"))}
    if web:
        out["web"] = Path(web)
    if spool:
        out["spool"] = Path(spool)
    return out


ORDER = ("service.key", "state.db", "spool", "web")  # (the store first: what it names is in what follows)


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


LOCK_WAIT_S = 60  # (a store's write lock, waited for)
_after_snapshot = None
_after_store = None  # (tests: what happens between the store's copy and the accounts')  # (tests: called with a repository's folder once its index is copied)


def _info(name: str, size: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.size, info.mode, info.mtime = size, 0o600, int(time.time())
    return info


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes):
    tar.addfile(_info(name, len(data)), io.BytesIO(data))


def _add_file(tar: tarfile.TarFile, src: Path, name: str) -> bool:
    """A file as it is now (False: gone meanwhile)."""
    try:
        f = open(src, "rb")  # noqa: SIM115 -- (closed below)
    except FileNotFoundError:
        return False
    with f:
        tar.addfile(_info(name, os.fstat(f.fileno()).st_size), f)
    return True


class _Held:
    """A SQLite database's write lock, held (its writers wait), and a copy of it made meanwhile."""

    def __init__(self, path: Path, copy: Path):
        self.path, self.copy = path, copy

    def __enter__(self):
        self.db = sqlite3.connect(self.path, timeout=LOCK_WAIT_S, isolation_level=None)
        self.db.execute("BEGIN IMMEDIATE")
        try:  # (copied by another connection: a backup from the one holding the lock never ends)
            read, out = sqlite3.connect(self.path), sqlite3.connect(self.copy)
            try:
                read.backup(out)
            finally:
                out.close()
                read.close()
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc):
        try:
            self.db.execute("ROLLBACK")
        finally:
            self.db.close()


def _add_live(tar: tarfile.TarFile, root: Path, name: str, tmp: Path, homes=None) -> int:
    """A folder of a running server's (the web front end's), as the module doc says."""
    every = [f for f in _files(root) if not f.name.endswith(".tmp")]
    repos = sorted({f.parent for f in every if f.name == "index.sqlite" and (f.parent / "files").is_dir()})
    items = sorted({f for f in every if f.name == "items.sqlite"})
    done: set[Path] = set()  # (files, and folders whose files are, in the backup)
    n = 0
    for db in items:
        n += _add_items(tar, db, root, name, tmp, done)
    for repo in repos:
        n += _add_repo(tar, repo, root, name, tmp, done, homes)
    for f in every:
        if f not in done and not any(r in f.parents for r in repos):
            try:
                _add(tar, f, f"{name}/{f.relative_to(root).as_posix()}", tmp)
                n += 1
            except FileNotFoundError:  # (gone meanwhile: a sign-in ended, a folder moved)
                pass
    return n


def _add_items(tar, db: Path, root: Path, name: str, tmp: Path, done: set) -> int:
    """Items (coulomb.items): the database and its files, under its write lock (a commit
    writes its files inside it), into `tmp` first; then into the backup."""
    from .items import files_of

    d = files_of(db)
    stage = tmp / "items"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir()
    copied = []
    with _Held(db, stage / "db"):
        for f in (_walk(d) if d.is_dir() else []):
            to = stage / "f" / f.relative_to(d)
            to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, to)
            copied.append((to, f))
    _add_file(tar, stage / "db", f"{name}/{db.relative_to(root).as_posix()}")
    for to, f in copied:
        _add_file(tar, to, f"{name}/{f.relative_to(root).as_posix()}")
    done.update([db, d])  # (and what's written in d since: the next backup's)
    shutil.rmtree(stage, ignore_errors=True)
    return 1 + len(copied)


def _walk(d: Path, skip=frozenset()):
    """Files below `d` (not temporary ones, nor in `skip`'s folders right below it)."""
    for dirpath, dirs, names in os.walk(d):
        if Path(dirpath) == d:
            dirs[:] = [x for x in dirs if x not in skip]
        for f in names:
            if not f.endswith(SKIP_SUFFIXES + (".tmp",)):
                yield Path(dirpath) / f


IN_PLACE = ("identity.cbor", "p/catalog.cbor", "views/*/head.cbor", "w/*/head.cbor")  # (layout.is_mutable's, below coulomb/)


def _in_place(files: Path) -> list[Path]:
    """A repository's files changed where they are (`layout.is_mutable`): its own and its
    sources' (coulomb/src/<id>/coulomb/...). Found by name, not by walking its objects."""
    out = []
    for base in [files / "coulomb", *sorted((files / "coulomb" / "src").glob("*/coulomb"))]:
        for pattern in IN_PLACE:
            out += sorted(p for p in base.glob(pattern) if p.is_file())
    return out


def _add_repo(tar, repo: Path, root: Path, name: str, tmp: Path, done: set, homes=None) -> int:
    """A repository's folder (see the module doc): its index and what changes in place under
    its write lock; then what's content-addressed and was there then, as it is."""
    from . import layout

    files, cache = repo / "files", repo / "cache"
    index, writer = repo / "index.sqlite", repo / "writer.cbor"

    def arc(f: Path) -> str:
        return f"{name}/{f.relative_to(root).as_posix()}"

    staged: dict[Path, bytes] = {}
    with _Held(index, tmp / "index"):
        for f in [writer, *_in_place(files), *(_walk(cache, skip={"memo"}) if cache.is_dir() else [])]:
            try:
                staged[f] = f.read_bytes()
            except FileNotFoundError:
                pass
        then = time.time_ns()
    if _after_snapshot is not None:
        _after_snapshot(repo)
    n, copied = 0, set()
    for f in _walk(repo, skip={"cache"}):
        if f in staged or f in done or f == index or f == writer or any(d in f.parents for d in done if d.is_dir()):
            continue
        if files not in f.parents:  # (keys, settings, another database: as it is)
            try:
                _add(tar, f, arc(f), tmp)
                n += 1
            except FileNotFoundError:
                pass
            continue
        rel = f.relative_to(files).as_posix()
        if rel.startswith(layout.ROOT):
            if layout.is_mutable(rel):
                continue  # (one since the index's copy: its next sync fetches or writes it again)
            try:
                if f.stat().st_mtime_ns > then:
                    continue  # (written since: the index copied doesn't name it)
            except FileNotFoundError:
                continue
        if _add_file(tar, f, arc(f)):
            n += 1
            copied.add(rel)
    if homes is not None:
        added = _home_since(tar, tmp / "index", arc(files), *homes)
        n += len(added)
        mine = {f.relative_to(files).as_posix(): d for f, d in staged.items() if files in f.parents}
        _send_again(tmp / "index", copied, added, mine, homes[0], files)
    _not_held(tmp / "index", copied)
    _add_file(tar, tmp / "index", arc(index))
    for f, data in staged.items():
        _add_bytes(tar, arc(f), data)
    done.add(repo)
    return n + 1 + len(staged)


def _home_since(tar, index: Path, files: str, then, now) -> list[str]:
    """What the repository left at home (`Store.leave_at_home`) since the store was copied:
    the store's copy (`then`, a host.SiteFiles) doesn't have it (or has a page as it was
    before), so it goes in the backup with the repository, from the host as it is now
    (`now`), and isn't at home in the copy."""
    from . import layout

    db = sqlite3.connect(index)
    try:
        owner = db.execute("SELECT v FROM meta WHERE k='owner'").fetchone()
        if owner is None:
            return []
        from .codec import decode

        iid = decode(owner[0])
        site = then.name_of(iid)
        added, done = [], []
        for (path,) in db.execute("SELECT path FROM at_home").fetchall():
            if site is not None and then.has(site, path):
                if path.startswith(layout.ROOT) or then.bucket is not None:
                    continue  # (content-addressed; or the bucket's, as it is now, either way)
                data = now.of(iid, path)  # (a page, made again since? the store's copy has its old one)
                if data is None or data == then.get(site, path):
                    continue
            else:
                data = now.of(iid, path)
            if data is not None:  # (else gone since: missing, as it would be)
                _add_bytes(tar, f"{files}/{path}", data)
                added.append(path)
            done.append((path,))
        db.executemany("DELETE FROM at_home WHERE path=?", done)
        db.commit()
        return added
    finally:
        db.close()


def _send_again(index: Path, held: set[str], added: list[str], in_place: dict[str, bytes], then, files: Path):
    """What the repository sent its site after the store was copied (`then`, a
    host.SiteFiles): journaled again in the copy, so once restored its next publish sends
    just that (`repo.publish_journal`). `held`: its files in the backup, from `files`;
    `added`: those it had left at home that the store's copy lacks (`_home_since`);
    `in_place`: its files changed in place, as copied."""
    from . import layout
    from .codec import decode

    def lacks(site, p):
        if not then.has(site, p):
            return True
        if p.startswith(layout.ROOT):
            return False  # (content-addressed)
        try:  # (a page, made again since the store's copy?)
            return (files / p).read_bytes() != then.get(site, p)
        except FileNotFoundError:
            return False

    db = sqlite3.connect(index)
    try:
        owner = db.execute("SELECT v FROM meta WHERE k='owner'").fetchone()
        site = then.name_of(decode(owner[0])) if owner else None
        if site is None:
            return
        again = sorted({p for p in held if lacks(site, p)} | set(added))
        again += [p for p, data in sorted(in_place.items()) if then.get(site, p) != data]
        db.executemany("INSERT INTO journal(path) VALUES(?)", [(p,) for p in again])
        db.commit()
    finally:
        db.close()


def _not_held(index: Path, copied: set[str]):
    """Objects the index copied holds whose files weren't copied (erased, or dropped, since
    the index's copy): not held in the copy (fetched again where they're still published).
    Those left at home (`Store.leave_at_home`) are still held: they're read from there."""
    from . import layout
    from .ids import owner_of

    db = sqlite3.connect(index)
    try:
        try:
            home = {r[0] for r in db.execute("SELECT path FROM at_home")}
        except sqlite3.OperationalError:  # (from before)
            home = set()
        for (oid,) in db.execute("SELECT id FROM objects WHERE held=1").fetchall():
            here = layout.obj(oid)
            if here not in copied and here not in home and layout.source_prefix(owner_of(oid)) + here not in copied:
                db.execute("UPDATE objects SET held=0 WHERE id=?", (oid,))
        db.commit()
    finally:
        db.close()


BUCKET = "bucket"  # (a deep backup's sites' files from the bucket: bucket/<site>/<path>)


def backup(where: dict[str, Path], out: Path, by: str, live: bool = False, sites=None, deep: bool = False) -> dict:
    """Write the backup to `out` (mode 600; never over a file). Returns its manifest.
    `live`: while the server runs (see the module doc). `sites`: the host's sites (a
    `host.SiteFiles`, with the bucket if they're in one), read for a live backup's accounts
    and, `deep`, copied whole from the bucket."""
    out = Path(out)
    for name, p in where.items():
        if not p.exists():
            raise BackupError(f"{name}: {p} isn't there")
    deep = deep and sites is not None and sites.bucket is not None
    if live and sites is None:
        raise BackupError("a live backup reads the host's sites: give them (sites=)")
    if sites is not None and sites.bucket is None and sites.in_bucket():
        raise BackupError("this server's sites are in a bucket: give its --sites-s3 (or the --config that has it)")
    manifest = {"format": BACKUP_FORMAT, "data_format": DATA_FORMAT, "made": int(time.time() * 1000), "by": by,
                "parts": sorted(where), "deep": deep}
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    files = 0
    try:
        with os.fdopen(fd, "wb") as raw, tarfile.open(fileobj=raw, mode="w:gz") as tar, \
                tempfile.TemporaryDirectory() as tmp:
            data = json.dumps(manifest, indent=1).encode()
            info = tarfile.TarInfo(MANIFEST)
            info.size, info.mode, info.mtime = len(data), 0o600, int(time.time())
            tar.addfile(info, io.BytesIO(data))
            homes = None
            for name, p in sorted(where.items(), key=lambda x: ORDER.index(x[0])):
                if live and name == "state.db":
                    homes = (_copy_store(tar, p, name, Path(tmp), sites), sites)
                    files += 1
                    if _after_store is not None:
                        _after_store()
                elif p.is_dir() and live:
                    files += _add_live(tar, p, name, Path(tmp), homes)
                elif p.is_dir():
                    for f in _files(p):
                        _add(tar, f, f"{name}/{f.relative_to(p).as_posix()}", Path(tmp))
                        files += 1
                else:
                    _add(tar, p, name, Path(tmp))
                    files += 1
            if deep:  # (last: what the accounts copied before name is all in the bucket by now)
                files += _add_bucket(tar, sites)
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    return {**manifest, "files": files}


def _copy_store(tar, src: Path, name: str, tmp: Path, sites):
    """The store, copied (a moment's): into the backup, and kept to read (a host.SiteFiles)."""
    from .kv import open_kv

    copy = tmp / "store.db"
    a, b = sqlite3.connect(src), sqlite3.connect(copy)
    try:
        a.backup(b)
    finally:
        b.close()
        a.close()
    _add_file(tar, copy, name)
    return type(sites)(open_kv(f"sqlite:///{copy}", lambda: int(time.time() * 1000)), sites.bucket)


def _add_bucket(tar, sites) -> int:
    """Every site's files in the bucket, an object at a time."""
    n = 0
    for name in sites.names():
        for path in sites.bulk(name):
            data = sites.get(name, path)
            if data is not None:  # (deleted since it was listed)
                _add_bytes(tar, f"{BUCKET}/{name}/{path}", data)
                n += 1
    return n


def restore(src: Path, where: dict[str, Path], bucket=None) -> dict:
    """Put a backup's parts where `where` says (each must not exist yet, or be
    an empty folder). Returns its manifest. A deep backup's sites' files go to
    `bucket` (the server's, from now: an S3Target), or, with none, into the store."""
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
        later = []
        for m in tar.getmembers():
            if m.name == MANIFEST:
                continue
            path = PurePosixPath(m.name)
            if not m.isfile() or path.is_absolute() or ".." in path.parts:
                raise BackupError(f"a member that can't be restored: {m.name!r}")
            top, rest = path.parts[0], path.parts[1:]
            if top == BUCKET and manifest.get("deep") and len(rest) >= 2:
                later.append(m)  # (once the store's there)
                continue
            if top not in manifest["parts"]:
                raise BackupError(f"a member outside its parts: {m.name!r}")
            dest = where[top].joinpath(*rest) if rest else where[top]
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f, tar.extractfile(m) as data:
                while chunk := data.read(1 << 20):
                    f.write(chunk)
        if later:
            _restore_bucket(tar, later, where["state.db"], bucket)
        if bucket is None and "spool" in manifest["parts"]:
            _spool_into_store(where["state.db"], where["spool"])
    return manifest


def _spool_into_store(store: Path, folder: Path):
    """Writes to a bucket not uploaded yet, restored where there's no bucket: into the store
    (where a host without one keeps the sites' files), in order."""
    from .codec import decode
    from .host import valid_path
    from .kv import open_kv
    from .spool import NS

    kv = open_kv(f"sqlite:///{store}", lambda: int(time.time() * 1000))
    for k, raw in kv.scan(NS, "q/"):
        e = decode(raw)
        name, _, path = e.get("k", "").partition("/")
        if e["op"] in ("put", "del") and valid_path(path):
            if e["op"] == "put":
                try:
                    kv.put("site/" + name, path, (folder / k[2:]).read_bytes())
                except FileNotFoundError:
                    pass
            elif not _mutable(path):
                kv.delete("site/" + name, path)
            kv.delete("size/" + name, path)
        kv.delete(NS, k)
    for k, _ in kv.scan(NS, "k/"):
        kv.delete(NS, k)
    shutil.rmtree(folder, ignore_errors=True)


def _mutable(path: str) -> bool:
    from . import layout

    return layout.is_mutable(path)


def _restore_bucket(tar, members, store: Path, bucket):
    """A deep backup's sites' files: into `bucket`, or with none into the store (where a
    host without a bucket keeps them)."""
    from .host import _object_type, valid_path
    from .kv import open_kv

    kv = open_kv(f"sqlite:///{store}", lambda: int(time.time() * 1000))
    for m in members:
        _, name, *rest = PurePosixPath(m.name).parts
        path = "/".join(rest)
        if not valid_path(path):
            raise BackupError(f"a member that can't be restored: {m.name!r}")
        with tar.extractfile(m) as f:
            data = f.read()
        if bucket is not None:
            if kv.get("held/" + name, path) is not None:
                continue  # (withheld: kept in the store, not put where readers read)
            bucket.under(name + "/").put(path, data, _object_type(path, data))
        else:
            kv.delete("held/" + name, path)
            kv.put("site/" + name, path, data)
            kv.delete("size/" + name, path)
    if bucket is not None:  # (withheld packs' stand-ins, and the catalogs naming them: `Host._stand_in`)
        from .host import public_catalog
        from .pack import CATALOG

        for name in {PurePosixPath(m.name).parts[1] for m in members}:
            for p2, data in kv.scan("standin/" + name):
                bucket.under(name + "/").put(p2, data, _object_type(p2, data))
            cat = kv.get("site/" + name, CATALOG)
            if cat is not None and kv.scan("standfor/" + name, "", None, 1):
                bucket.under(name + "/").put(CATALOG, public_catalog(kv, name, CATALOG, cat))
