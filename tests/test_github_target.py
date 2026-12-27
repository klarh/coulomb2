"""GitHubTarget: publishing through the GitHub API (no git binary), one
commit per round, and a true compare-and-swap on the view head."""

import pytest

from coulomb import layout
from coulomb.codec import encode
from coulomb.transport import GitHubTarget, make_target, round_fetcher
from tests.fake_github import FakeGitHub
from tests.test_multidevice import frontier, join, post, replayed_roots


def gh_target(gh, **kw):
    return GitHubTarget(gh.repo, "gh-pages", "t0ken", request=gh, **kw)


def publish(repo, gh, world, target=None):
    target = target or gh_target(gh)
    return repo.sync_publish(round_fetcher(target, repo.authority.locations, world.fetcher), target, backoff=0)


def test_publishes_one_commit_per_round_and_reads_fresh(world):
    gh = FakeGitHub()
    alice = world.identity("alice")
    for i in range(5):
        alice.create(post(f"p{i}"))
    t = gh_target(gh)
    rep = publish(alice, gh, world, t)
    assert rep["rounds"] == 1 and t.commits == 1  # content + head in a single commit
    files = gh.files()
    assert layout.IDENTITY in files and layout.view_head("mine") in files
    assert t.read(layout.view_head("mine")) == files[layout.view_head("mine")]
    # the same files a directory publish produces
    d = world.host("alice")
    alice.publish(d)
    on_disk = {str(p.relative_to(d.root)): p.read_bytes() for p in d.root.rglob("*") if p.is_file()}
    assert files == {k: v for k, v in on_disk.items() if not k.startswith(".coulomb")}

    alice.create(post("again"))
    rep = publish(alice, gh, world, t)
    # one commit for the round; deletions (collected nodes, erasures) follow the
    # confirmation in a second one, never deferred to a later post
    assert t.commits == 2 + bool(rep["last"]["deleted"]) and t.read(layout.view_head("mine")) == gh.files()[layout.view_head("mine")]


def test_prefix_and_make_target(monkeypatch):
    gh = FakeGitHub()
    t = gh_target(gh, prefix="/docs/")
    t.put("a.txt", b"hi")
    t.put("b.bin", b"\xff\x00")
    t.finish()
    assert gh.files() == {"docs/a.txt": b"hi", "docs/b.bin": b"\xff\x00"}
    assert t.read("b.bin") == b"\xff\x00" and t.read("missing") is None
    t.delete("a.txt")
    t.finish()
    assert set(gh.files()) == {"docs/b.bin"}
    with pytest.raises(ValueError):
        make_target(None, github="alice/site")  # no token
    monkeypatch.setenv("COULOMB_GITHUB_TOKEN", "x")
    mt = make_target(None, github="alice/site@main", prefix="docs")
    assert (mt.repo, mt.branch, mt.prefix) == ("alice/site", "main", "docs/")


def test_head_cas_rebases_over_unrelated_pushes_and_loses_to_head_changes(world):
    gh = FakeGitHub()
    t = gh_target(gh)
    t.put("x", b"1")
    t.finish()
    head = layout.view_head("mine")
    # unrelated push between our tip read and the ref update: rebased, still succeeds
    gh.before_ref_update = lambda b: gh.push_file(b, "other.html", b"someone else")
    t.put("page.html", b"mine")
    assert t.put_if(head, b"H1", None)
    assert gh.files()[head] == b"H1" and gh.files()["other.html"] == b"someone else"
    assert gh.files()["page.html"] == b"mine"
    # the head itself changed: the swap fails (our staged content still lands)
    gh.before_ref_update = lambda b: gh.push_file(b, head, b"H2")
    t.put("late.html", b"late")
    assert not t.put_if(head, b"H3", b"H1")
    assert gh.files()[head] == b"H2" and gh.files()["late.html"] == b"late"


def test_two_devices_race_on_github(world):
    gh = FakeGitHub()
    alice = world.identity("alice")
    world.host("alice")
    for i in range(5):
        alice.create(post(f"old {i}"))
    publish(alice, gh, world)
    desk = join(world, alice, "desk")  # granted via the directory host; then everything goes to GitHub
    publish(alice, gh, world)
    desk.refresh_identity(round_fetcher(gh_target(gh), alice.authority.locations, world.fetcher))
    alice.create(post("laptop"))
    desk.create(post("desk"))
    ta, td = gh_target(gh), gh_target(gh)
    fa = round_fetcher(ta, alice.authority.locations, world.fetcher)
    fd = round_fetcher(td, alice.authority.locations, world.fetcher)
    pa, pd = alice.prepare_round(fa), desk.prepare_round(fd)
    assert alice.push_round(ta, pa)["head_written"]
    lost = desk.push_round(td, pd)
    assert not lost["head_written"] and lost["reason"] == "head changed"
    desk.sync_publish(fd, td, backoff=0)
    alice.sync_publish(fa, ta, backoff=0)
    from coulomb.codec import decode

    live = decode(gh.files()[layout.view_head("mine")])
    for dev in (alice, desk):
        assert frontier(live)[dev.keys["wid"]] == dev.store.head_seq(alice.iid, dev.keys["wid"])
    # mirror GitHub into the directory host so a fresh replay sees what GitHub serves
    host = world.host("alice")
    for p, data in gh.files().items():
        host.put(p, data)
    assert live["roots"] == replayed_roots(world, alice, "replay")
    assert encode(live) == gh.files()[layout.view_head("mine")]


def test_a_branch_read_late_after_our_own_commit():
    """GitHub may answer a read of the branch with where it was a moment ago (and a browser's cache
    would keep that answer): the next commit is refused on it, so it goes on ours."""
    gh = FakeGitHub(repo="alice/site")
    gh.init("main")
    stale = {}

    def late(method, path, body=None):
        if method == "GET" and "/git/ref/heads/main" in path and stale.get("sha"):
            return 200, {"object": {"sha": stale["sha"]}}
        return gh(method, path, body)

    t = GitHubTarget("alice/site", "main", "t", request=late)
    t.put("a.txt", b"one")
    t.finish()
    stale["sha"] = gh.commits[gh.refs["main"]]["parents"][0]  # (the branch as before that commit, from now on)
    t2 = GitHubTarget("alice/site", "main", "t", request=late)
    t2.put("b.txt", b"two")
    assert t2.finish()
    files = gh.files("main")
    assert files["a.txt"] == b"one" and files["b.txt"] == b"two"
    asks = [p for m, p in gh.calls if "/git/ref/heads/main" in p and m == "GET"]
    assert len(asks) == len(set(asks))  # (each read its own address: no cache answers it)


def test_nothing_changed_is_no_commit():
    """Files put again as they are (a round replayed), or nothing to take out: no commit -- an
    empty one would still be a Pages build."""
    gh = FakeGitHub(repo="alice/site")
    gh.init("main")
    t = GitHubTarget("alice/site", "main", "t", request=gh)
    t.put("a.txt", b"one")
    t.finish()
    n = len(gh.commits)
    t2 = GitHubTarget("alice/site", "main", "t", request=gh)
    t2.put("a.txt", b"one")
    t2.delete("never-there.txt")
    assert t2.finish() and len(gh.commits) == n
    t3 = GitHubTarget("alice/site", "main", "t", request=gh)
    t3.put("a.txt", b"two")
    t3.finish()
    assert len(gh.commits) == n + 1 and gh.files("main")["a.txt"] == b"two"


def test_reads_a_mostly_text_file_byte_for_byte():
    """GitHub's contents API re-encodes a file it takes for text (mostly ASCII: a small record)
    as UTF-8 from a Windows-1252 guess, so reads go by the file's blob instead. A profile record
    as one was published, which came back 89 bytes for 79."""
    record = bytes.fromhex(
        "a3646e616d6578194d61747468657720286f6e206769746875622070616765732964747970657163"
        "6f756c6f6d622e70726f66696c654031656e6f6e636550fdf903424917240f86f3d2ad3672f9da")
    gh = FakeGitHub()
    t = gh_target(gh)
    t.put("coulomb/o/x", record)
    t.finish()
    assert gh("GET", f"raw:/repos/{gh.repo}/contents/coulomb/o/x?ref={t._tip()}")[1] != record  # (as GitHub does)
    assert t.read("coulomb/o/x") == record
    assert t.read("coulomb/o/missing") is None
