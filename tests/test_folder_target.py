"""Local folder destinations and their safeguards (FolderTarget): a folder
is claimed for one identity; an occupied folder is refused unless adopted,
and then files that were there are backed up before they're replaced or
deleted; paths can't escape; the app refuses folders that are too broad or
hold its own data, and reports a folder taken over later without retrying."""

import json
from pathlib import Path

import pytest

from coulomb.transport import DirFetcher, FolderTarget, TargetConflict
from coulomb_app.controller import Client
from coulomb_app.destinations import DestinationError

ALICE, BOB = "c1ialice", "c1ibob"


def test_empty_folder_is_claimed_and_kept_for_its_identity(tmp_path):
    site = tmp_path / "site"
    assert FolderTarget.inspect(site)["state"] == "missing"
    t = FolderTarget(site, ALICE)
    t.put("index.html", b"hi")
    assert json.loads((site / FolderTarget.MARK).read_text())["identity"] == ALICE
    assert FolderTarget.inspect(site) == {"state": "claimed", "owner": ALICE, "sample": [], "more": False}
    FolderTarget(site, ALICE).put("index.html", b"again")  # the same identity: fine
    with pytest.raises(TargetConflict, match="another identity"):
        FolderTarget(site, BOB).put("index.html", b"mine now")
    assert (site / "index.html").read_bytes() == b"again"


def test_hidden_entries_dont_count(tmp_path):
    site = tmp_path / "site"
    (site / ".git").mkdir(parents=True)
    (site / ".git" / "HEAD").write_text("ref")
    (site / ".DS_Store").write_bytes(b"x")
    assert FolderTarget.inspect(site)["state"] == "empty"
    FolderTarget(site, ALICE).put("index.html", b"hi")


def test_occupied_folder_needs_adopting_then_backs_up(tmp_path):
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("my hand-made page")
    (site / "notes.txt").write_text("keep me")
    (site / "old.html").write_text("an old page")
    info = FolderTarget.inspect(site)
    assert info["state"] == "occupied" and info["sample"] == ["index.html", "notes.txt", "old.html"]
    with pytest.raises(TargetConflict, match="already has files"):
        FolderTarget(site, ALICE).put("index.html", b"generated")
    assert (site / "index.html").read_text() == "my hand-made page" and not (site / FolderTarget.MARK).exists()

    t = FolderTarget(site, ALICE, adopt=True)
    t.put("index.html", b"generated")
    t.put("index.html", b"generated again")  # ours now: no second backup
    t.delete("old.html")
    t.put("page/1.html", b"new")
    t.finish()
    backups = list((site / FolderTarget.BACKUP).rglob("*.*"))
    assert sorted(p.name for p in backups) == ["index.html", "old.html"]
    assert {p.read_text() for p in backups} == {"my hand-made page", "an old page"}
    assert (site / "notes.txt").read_text() == "keep me"  # never touched
    mark = json.loads((site / FolderTarget.MARK).read_text())
    assert mark["preexisting"] == ["notes.txt"]  # still protected


def test_paths_stay_inside(tmp_path):
    t = FolderTarget(tmp_path / "site", ALICE)
    for bad in ("../escape.html", "/etc/passwd", "a/../../x", FolderTarget.MARK, ".coulomb-backup/x", "a\\b", ""):
        with pytest.raises(TargetConflict):
            t.put(bad, b"x")
    assert not (tmp_path / "escape.html").exists()


def test_app_folder_destinations(tmp_path):
    c = Client(tmp_path / "app", DirFetcher({}))
    site = tmp_path / "public"
    # a local-only identity: its home is a folder, served at a file: address
    a = c.create("Alice", site.as_uri() + "/", [{"kind": "dir", "path": str(site)}])["id"]
    c.post(a, "kept on this machine")
    assert c.flush(a)[a]["published"]
    assert "kept on this machine" in (site / "index.html").read_text()
    assert json.loads((site / FolderTarget.MARK).read_text())["identity"] == c.whoami(a)["identity"]

    for bad, why in [("relative/dir", "full path"), (str(Path.home()), "too broad"), ("/", "too broad"),
                     (str(tmp_path / "app" / "x"), "app's own data"), (str(tmp_path), "app's own data")]:
        with pytest.raises(DestinationError, match=why):
            c.add_destination(a, {"kind": "dir", "path": bad})

    # an occupied folder: refused, then adopted with its files backed up
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "index.html").write_text("hand-made")
    (docs / "cv.pdf").write_bytes(b"%PDF")
    with pytest.raises(DestinationError, match="already has files"):
        c.add_destination(a, {"kind": "dir", "path": str(docs)})
    c.add_destination(a, {"kind": "dir", "path": str(docs), "adopt": True})
    assert c.flush(a)[a]["published"]
    assert "kept on this machine" in (docs / "index.html").read_text()
    assert (docs / "cv.pdf").read_bytes() == b"%PDF"
    assert [p.read_text() for p in (docs / FolderTarget.BACKUP).rglob("index.html")] == ["hand-made"]

    # another identity can't take a claimed folder
    b = c.create("Bob", "https://bob.example/", [])["id"]
    with pytest.raises(DestinationError, match="another identity"):
        c.add_destination(b, {"kind": "dir", "path": str(site)})

    # a folder that's taken over after it was added: reported, not retried
    other = tmp_path / "other"
    c.add_destination(a, {"kind": "dir", "path": str(other), "required": True})
    other.mkdir()
    (other / FolderTarget.MARK).write_text(json.dumps({"identity": "c1isomeoneelse"}))
    c.post(a, "next")
    st = c.flush(a)[a]
    row = next(r for r in st["destinations"] if r["label"].endswith(str(other)))
    assert row["error_kind"] == "occupied" and not st["retry"] and not st["published"]
    assert "the folder holds other files" in st["summary"]
