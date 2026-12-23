"""The server's numbers beyond requests (coulomb.metrics; Moderation → Server): accounts
open and how long opening one takes, syncs and those running late, pages waiting, memory,
disk, the directory's reading, and what limits refuse; added across workers where each
process has its own."""
import threading
import time

from coulomb import metrics
from coulomb.handles import Rate
from coulomb.search import SearchError, SearchIndex

from .test_hosted import Browser, Server


def _gauges(snap):
    return {n: v for n, lb, v in snap["gauges"] if not lb}


def _hist(snap, name):
    return next((h for n, lb, h in snap["hists"] if n == name and not lb), None)


def _limited(snap):
    return {lb["kind"]: v for n, lb, v in snap["counters"] if n == "limited"}


def test_accounts_syncs_pages_and_disk(tmp_path):
    metrics.reset()
    s = Server(tmp_path)
    try:
        b = Browser(s)
        b.post("/app/signup", name="alice", display="Alice", password="x" * 12)
        s.web.sync_all(wait=True)
        snap = metrics.snapshot()
        g = _gauges(snap)
        assert g["accounts.open"] == 1 and g["sessions"] == 1 and g["pages.waiting"] == 0
        assert g["disk.free_gb"] > 0 and g["sync.late"] == 0
        assert _hist(snap, "sync")[-1] >= 1

        # (opening one again: timed)
        acct = s.web.accounts["alice"]
        s.web._unload(acct, keep=True)
        assert _gauges(metrics.snapshot())["accounts.closed"] == 1
        b.get("/app/")
        assert _hist(metrics.snapshot(), "account.open")[-1] >= 1

        # (late: past its due time by more than LATE_S)
        s.web.sync_all(wait=True)
        acct = s.web.accounts["alice"]
        now = acct.synced + s.web.idle_every + 60
        acct.seen = 0
        n, most = s.web.late(now)
        assert n == 1 and abs(most - 60) < 0.01
        assert s.web.late(acct.synced + 1) == (0, 0.0)

        # (a page waiting on /app/events is counted while it waits)
        s.web.events_wait = 2
        v = acct.versions
        t = threading.Thread(target=b.get, args=(f"/app/events?chat={v['chat']}&posts={v['posts']}",))
        t.start()
        for _ in range(100):
            if s.web._waiting:
                break
            time.sleep(0.01)
        assert _gauges(metrics.snapshot())["pages.waiting"] == 1
        t.join()
        assert s.web._waiting == 0

        # (and the Server page draws them)
        from coulomb_app import web_metrics

        page = web_metrics.page(s.roles["/host"].kv)
        assert "<h3>Accounts open</h3>" in page and "<h3>Disk free</h3>" in page
    finally:
        s.web.stop()
        metrics.reset()


def test_the_directory_reading(tmp_path):
    metrics.reset()
    s = Server(tmp_path)
    try:
        Browser(s).post("/app/signup", name="alice", display="Alice", password="x" * 12)
        d = next(p.directory for p in s.web.parts if getattr(p, "directory", None))
        assert "directory.behind_s" not in _gauges(metrics.snapshot())  # (never read yet)
        d.sync()
        snap = metrics.snapshot()
        assert 0 <= _gauges(snap)["directory.behind_s"] < 5 and _gauges(snap)["directory.failing"] == 0
        assert _hist(snap, "directory.read")[-1] == 1
    finally:
        s.web.stop()
        metrics.reset()


def test_what_limits_refuse_is_counted(tmp_path):
    metrics.reset()
    try:
        r = Rate(per_s=0, burst=1, kind="lookups.visitor")
        assert r.take() and not r.take() and not r.take()
        assert not Rate(per_s=0, burst=0).take()  # (no kind: not counted)
        idx = SearchIndex(tmp_path / "s.sqlite")
        idx.qps = 1
        refused = 0
        for _ in range(3):
            try:
                idx.limit()
            except SearchError:
                refused += 1
        assert _limited(metrics.snapshot()) == {"lookups.visitor": 2, "search": refused} and refused
    finally:
        metrics.reset()


def test_wrong_passwords_past_the_limit_are_counted(tmp_path):
    metrics.reset()
    s = Server(tmp_path)
    try:
        Browser(s).post("/app/signup", name="alice", display="Alice", password="x" * 12)
        b = Browser(s)
        for _ in range(12):
            b.post("/app/login", name="alice", password="wrong")
        assert _limited(metrics.snapshot()).get("signin", 0) >= 1
    finally:
        s.web.stop()
        metrics.reset()


def test_merged_across_workers():
    """Each process's accounts and memory, added; disk free, the least; shared state, the largest."""
    def snap(open_, mem, disk, spool):
        return {"counters": [], "hists": [], "minutes": {},
                "gauges": [["accounts.open", {}, open_], ["memory.mb", {}, mem], ["disk.free_gb", {}, disk],
                           ["spool.pending", {}, spool]]}

    g = _gauges(metrics.merge([snap(3, 100, 50, 7), snap(4, 120, 20, 7)]))
    assert g == {"accounts.open": 7, "memory.mb": 220, "disk.free_gb": 20, "spool.pending": 7}
    assert metrics._memory_mb() is None or metrics._memory_mb() > 1


def test_sign_ins_counted_as_they_come_and_go(tmp_path):
    s = Server(tmp_path)
    try:
        a, b = Browser(s), Browser(s)
        a.post("/app/signup", name="alice", display="Alice", password="x" * 12)
        b.post("/app/signup", name="bob", display="Bob", password="x" * 12)
        assert s.web._sessions() == 2
        b.post("/app/logout")
        assert s.web._sessions() == 1
        s.restart()  # (counted from what's kept)
        assert s.web._sessions() == 1
    finally:
        s.web.stop()


def test_lateness_worked_out_once_an_update(tmp_path, monkeypatch):
    metrics.reset()
    s = Server(tmp_path)
    try:
        calls = []
        real = s.web.late
        monkeypatch.setattr(s.web, "late", lambda now=None: calls.append(1) or real(now))
        metrics.snapshot()
        assert len(calls) == 1
    finally:
        s.web.stop()
        metrics.reset()
