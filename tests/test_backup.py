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
