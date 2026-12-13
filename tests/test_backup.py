"""A stopped server's data as one file and back (coulomb.backup): copied as
it is (sealed things sealed), sessions left out, never over what's there,
never while the server runs, and only into a version that reads its data
format."""

import io
import json
import sqlite3
import tarfile

import pytest

from coulomb import backup, serve
from coulomb.kv import MemoryKV
from coulomb.services import now_ms


def server_dir(d):
    (d / "web" / "alice" / "private").mkdir(parents=True)
    (d / "web" / "_sessions").mkdir()
    (d / "service.key").write_bytes(b"k" * 32)
    db = sqlite3.connect(d / "state.db")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("CREATE TABLE kv (k TEXT, v BLOB)")
    db.execute("INSERT INTO kv VALUES ('server', ?)", (b"coulomb-data@1",))
    db.commit()  # (left open: the rows are in the write-ahead log)
    (d / "web" / "alice" / "master.web").write_text("{}")
    (d / "web" / "alice" / "private" / "dm.sealed").write_bytes(b"\x00sealed")
    (d / "web" / "alice" / "index.sqlite-wal").write_bytes(b"wal")
    (d / "web" / "_sessions" / "s.json").write_text("{}")
    return db


def test_backup_and_restore(tmp_path, capsys):
    old = tmp_path / "old"
    db = server_dir(old)
    out = tmp_path / "server.tar.gz"
    assert serve.data(["backup", str(out), "--dev", str(old)]) == 0
    assert out.stat().st_mode & 0o077 == 0
    assert serve.data(["backup", str(out), "--dev", str(old)]) == 1  # (never over a file)
    db.close()
    with tarfile.open(out) as t:
        names = set(t.getnames())
    assert {"coulomb-backup.json", "service.key", "state.db", "web/alice/master.web",
            "web/alice/private/dm.sealed"} == names  # (no sessions, no write-ahead logs)

    new = tmp_path / "new"
    assert serve.data(["restore", str(out), "--dev", str(new)]) == 0
    assert (new / "web" / "alice" / "private" / "dm.sealed").read_bytes() == b"\x00sealed"
    assert sqlite3.connect(new / "state.db").execute("SELECT v FROM kv").fetchone()[0] == b"coulomb-data@1"
    assert not (new / "web" / "_sessions").exists()
    assert serve.data(["restore", str(out), "--dev", str(new)]) == 1  # (never over what's there)
    assert "is there already" in capsys.readouterr().out


def test_backup_reads_the_config(tmp_path):
    """`backup --config FILE`: the key, store and web folder the server uses (relative to the file)."""
    d = tmp_path / "srv"
    server_dir(d).close()
    conf = d / "config.toml"
    conf.write_text('store = "sqlite:///state.db"\nkey = "service.key"\n[web]\ndir = "web"\n')
    out = tmp_path / "b.tgz"
    assert serve.data(["backup", str(out), "--config", str(conf)]) == 0
    with tarfile.open(out) as t:
        assert "web/alice/master.web" in t.getnames()


def test_not_while_the_server_runs(tmp_path, capsys):
    d = tmp_path / "srv"
    server_dir(d).close()
    with backup.Lock(d / "service.key").take():
        assert serve.data(["backup", str(tmp_path / "b.tgz"), "--dev", str(d)]) == 1
    assert "the server is running" in capsys.readouterr().out
    assert serve.data(["backup", str(tmp_path / "b.tgz"), "--dev", str(d)]) == 0


def test_only_a_version_that_reads_the_data(tmp_path):
    kv = MemoryKV(now_ms)
    backup.check_format(kv)
    assert kv.get("server", "data_format") == backup.DATA_FORMAT.encode()
    backup.check_format(kv)  # (the same: fine)
    kv.put("server", "data_format", b"coulomb-data@2")
    with pytest.raises(backup.BackupError, match="can't read"):
        backup.check_format(kv)

    bad = tmp_path / "newer.tar.gz"
    with tarfile.open(bad, "w:gz") as t:
        data = json.dumps({"format": backup.BACKUP_FORMAT, "data_format": "coulomb-data@2",
                           "parts": ["service.key"]}).encode()
        info = tarfile.TarInfo(backup.MANIFEST)
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    with pytest.raises(backup.BackupError, match="move its accounts with archives"):
        backup.restore(bad, {"service.key": tmp_path / "x" / "service.key"})


def test_a_backup_cant_write_outside_its_parts(tmp_path):
    bad = tmp_path / "evil.tar.gz"
    with tarfile.open(bad, "w:gz") as t:
        for name, data in ((backup.MANIFEST, json.dumps({"format": backup.BACKUP_FORMAT,
                                                         "data_format": backup.DATA_FORMAT,
                                                         "parts": ["web"]}).encode()),
                           ("web/../../escaped", b"x")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    with pytest.raises(backup.BackupError, match="can't be restored"):
        backup.restore(bad, {"web": tmp_path / "new" / "web"})
    assert not (tmp_path / "escaped").exists()


# --- live: while the server runs ----------------------------------------------------------------


def disk_server(d, *extra):
    from types import SimpleNamespace

    from coulomb.serve import build, parse_args, web_dir
    from coulomb_app.hosted import Web

    a = parse_args(["--dev", str(d), "--open-signup", *extra])
    roles = build(a)
    return SimpleNamespace(roles=roles, web=Web(roles, a.public_url, web_dir(a), background=False))


def _held_files_there(repo):
    """Every object the repository's index says it holds is in its folder, or left at its
    home (`Store.leave_at_home`) and there: on the host of the server the folder is in."""
    from coulomb import layout
    from coulomb.host import SiteFiles
    from coulomb.ids import owner_of
    from coulomb.kv import open_kv

    db = sqlite3.connect(repo / "index.sqlite")
    held = [oid for (oid,) in db.execute("SELECT id FROM objects WHERE held=1")]
    home = {p for (p,) in db.execute("SELECT path FROM at_home")}
    db.close()
    server = next(p for p in repo.parents if (p / "state.db").exists())
    sites = SiteFiles(open_kv(f"sqlite:///{server / 'state.db'}", lambda: 0))
    files = repo / "files"

    def there(o):
        mine, theirs = layout.obj(o), layout.source_prefix(owner_of(o)) + layout.obj(o)
        return ((files / mine).exists() or (files / theirs).exists()
                or mine in home and sites.of(owner_of(o), mine) is not None)

    return held and all(there(o) for o in held)


def _repo(web_dir, name):
    return next((web_dir / name / "profiles").glob("*/device"))


def test_a_live_backup_while_an_account_writes(tmp_path):
    """Made while the server runs and an account posts: restored, the account opens, its
    posts up to the copy are there, and it posts and publishes on (its writer doesn't fork)."""
    import threading

    from .test_hosted import PNG, Browser, follow_by_name

    old, out = tmp_path / "old", tmp_path / "live.tar.gz"
    srv = disk_server(old)
    alice, bob = Browser(srv), Browser(srv)
    alice.post("/app/signup", name="alice", password="correct horse")
    bob.post("/app/signup", name="bob", password="battery staple")
    follow_by_name(bob, "alice")
    alice.post("/app/post", text="before the backup", files=[("d.png", PNG)], alt="a dot", back="/app/")
    srv.web.sync_all(wait=True)

    stop, posted, errors = threading.Event(), [], []

    def keep_posting():
        writer = Browser(srv)
        writer.post("/app/login", name="alice", password="correct horse")
        i = 0
        while not stop.is_set():
            try:
                writer.post("/app/post", text=f"during {i}", back="/app/")
                posted.append(i)
                srv.web.sync_all(wait=True)
            except Exception as e:  # noqa: BLE001 -- (checked below)
                errors.append(e)
            i += 1

    t = threading.Thread(target=keep_posting)
    t.start()
    for _ in range(600):
        if len(posted) >= 3 or errors:
            break
        threading.Event().wait(0.05)
    assert not errors, errors
    assert serve.data(["backup", str(out), "--dev", str(old), "--live"]) == 0
    stop.set()
    t.join()
    srv.web.stop()
    assert not errors and len(posted) >= 3

    new = tmp_path / "new"
    assert serve.data(["restore", str(out), "--dev", str(new)]) == 0
    assert _held_files_there(_repo(new / "web", "alice"))
    srv = disk_server(new)
    try:
        alice, bob = Browser(srv), Browser(srv)
        _, page = alice.post("/app/login", name="alice", password="correct horse")
        assert "before the backup" in page and "during 0" in page
        alice.post("/app/post", text="after the restore", back="/app/")
        srv.web.sync_all(wait=True)
        bob.post("/app/login", name="bob", password="battery staple")
        srv.web.sync_all(wait=True)
        page = bob.get("/app/")[1]
        assert "after the restore" in page  # (published, and it verifies: the writer goes on, no gap)
        assert not srv.web.accounts["alice"].sync_error
    finally:
        srv.web.stop()


def test_a_live_backup_marks_what_went_meanwhile_not_held(tmp_path, monkeypatch):
    """An object erased between the index's copy and its file's: not held in the copy. (A
    follower's copy of someone's post: what's ours is left at home, not in the folder.)"""
    from .test_hosted import Browser, follow_by_name

    old, out = tmp_path / "old", tmp_path / "live.tar.gz"
    srv = disk_server(old)
    alice, bob = Browser(srv), Browser(srv)
    alice.post("/app/signup", name="alice", password="correct horse")
    bob.post("/app/signup", name="bob", password="battery staple")
    alice.post("/app/post", text="a post", back="/app/")
    follow_by_name(bob, "alice")
    srv.web.sync_all(wait=True)
    repo = _repo(old / "web", "bob")
    gone = []

    def erase_one(r):
        if r == repo and not gone:
            f = next(p for p in (r / "files" / "coulomb" / "src").rglob("*") if p.is_file() and "/coulomb/o/" in str(p))
            gone.append(f.relative_to(r / "files").as_posix())
            f.unlink()

    monkeypatch.setattr(backup, "_after_snapshot", erase_one)
    assert serve.data(["backup", str(out), "--dev", str(old), "--live"]) == 0
    srv.web.stop()
    new = tmp_path / "new"
    assert serve.data(["restore", str(out), "--dev", str(new)]) == 0
    restored = _repo(new / "web", "bob")
    assert gone and not (restored / "files" / gone[0]).exists()
    assert _held_files_there(restored)  # (the one gone: not held)


def test_what_changes_in_place_is_found_by_name(tmp_path):
    """The live backup finds a repository's mutable files by name (under its lock, without
    walking every object): every one `layout.is_mutable` says, its own and its sources'."""
    from coulomb import layout

    from .test_hosted import Browser, follow_by_name

    srv = disk_server(tmp_path / "d")
    try:
        alice, bob = Browser(srv), Browser(srv)
        alice.post("/app/signup", name="alice", password="correct horse")
        bob.post("/app/signup", name="bob", password="battery staple")
        follow_by_name(alice, "bob")
        bob.post("/app/post", text="hi", back="/app/")
        alice.post("/app/post", text="hello", back="/app/")
        srv.web.sync_all(wait=True)
        files = _repo(tmp_path / "d" / "web", "alice") / "files"
        mutable = {p for p in files.rglob("*") if p.is_file()
                   and layout.is_mutable(p.relative_to(files).as_posix()) and not p.name.endswith(".tmp")}
        assert any("/src/" in str(p) for p in mutable) and set(backup._in_place(files)) == mutable
    finally:
        srv.web.stop()
