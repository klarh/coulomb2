"""Numbered upgrade steps (coulomb.upgrade, `coulomb-serve upgrade`): run once
and in order, in batches that pick up where they stopped; expand steps that
older releases can live with, contract steps that wait until no release
that needs the old shape is left in the other slot; and steps run again
when an older release served the data since."""

import json
import types

import pytest

from coulomb import serve, upgrade
from coulomb.kv import MemoryKV, open_kv
from coulomb.services import now_ms


class Clock:
    def __init__(self):
        self.t = 1_000

    def __call__(self):
        self.t += 1
        return self.t


def counting(steps: upgrade.Steps, rows: int = 5, batch: int = 2):
    """Steps 1 (expand, batched over `rows`), 2 (contract, needs 1), 3 (expand); `ran` lists every batch."""
    ran = []

    @steps.server(1, "copy rows into the new shape")
    def _(ctx, cursor):
        start = cursor or 0
        for i in range(start, min(start + batch, rows)):
            ctx.kv.put("new", str(i), b"x")
        ran.append((1, start))
        return upgrade.DONE if start + batch >= rows else start + batch

    @steps.server(2, "drop the old shape", contract=True, needs=1)
    def _(ctx, cursor):
        ctx.kv.delete("old", "all")
        ran.append((2, cursor))
        return upgrade.DONE

    @steps.server(3, "add an index")
    def _(ctx, cursor):
        ran.append((3, cursor))
        return upgrade.DONE

    return ran


def releases(level: int):
    """The same steps as a release at `level` knows them."""
    s = upgrade.Steps()
    ran = counting(s)
    s.steps = s.steps[:level]
    return s, ran


def quiet(*_):
    pass


def test_steps_are_numbered_in_order():
    s = upgrade.Steps()
    with pytest.raises(ValueError):
        s.server(2, "skips one")(lambda ctx, c: None)
    s.server(1, "first")(lambda ctx, c: None)
    with pytest.raises(ValueError):
        s.account(2, "needs a level above its own", contract=True, needs=3)(lambda ctx, c: None)
    s.account(2, "fine", contract=True)(lambda ctx, c: None)
    assert s.level == 2 and s.of("account")[0].needs == 2 and s.floor_of("account") == 2
    assert upgrade.STEPS.level == len(upgrade.STEPS.steps)


def test_a_new_store_starts_at_this_level_an_old_one_at_zero():
    steps = upgrade.Steps()
    ran = counting(steps)
    kv = MemoryKV(now_ms)
    m = upgrade.server_marker(kv, steps).load()  # (new: the data format is stamped now)
    assert m["done"] == [1, 2, 3] and m["floor"] == 1 and m["served"] == 3 and m["again"] == []
    assert upgrade.run(steps, "server", upgrade.ServerContext(kv), upgrade.KVMarker(kv), log=quiet)["ran"] == []
    assert ran == []

    old = MemoryKV(now_ms)
    old.put("server", "data_format", b"coulomb-data@1")  # (a store from before steps)
    marker = upgrade.server_marker(old, steps)
    assert marker.load()["done"] == []
    got = upgrade.run(steps, "server", upgrade.ServerContext(old), marker, log=quiet)
    assert got["ran"] == [1, 2, 3] and got["finished"] and marker.load()["floor"] == 1


def old_store(steps=None):
    kv = MemoryKV(Clock())
    kv.put("server", "data_format", b"coulomb-data@1")
    kv.put("old", "all", b"y")
    return kv, upgrade.KVMarker(kv)


def test_batches_pick_up_where_they_stopped():
    steps = upgrade.Steps()
    ran = counting(steps, rows=5, batch=2)
    kv, marker = old_store()
    ctx = upgrade.ServerContext(kv)
    got = upgrade.run(steps, "server", ctx, marker, budget_s=0, log=quiet)  # (stops before its first batch)
    assert not got["finished"] and ran == []
    boom = steps.steps[0].run

    def crash_after_two(ctx, cursor):
        if cursor == 4:
            raise RuntimeError("power cut")
        return boom(ctx, cursor)

    steps.steps[0] = upgrade.Step(1, "copy", "server", crash_after_two)
    with pytest.raises(RuntimeError):
        upgrade.run(steps, "server", ctx, marker, log=quiet)
    assert marker.load()["cursor"] == {"n": 1, "at": 4} and ran == [(1, 0), (1, 2)]
    steps.steps[0] = upgrade.Step(1, "copy", "server", boom)
    got = upgrade.run(steps, "server", ctx, marker, log=quiet)
    assert got["finished"] and ran[2:] == [(1, 4), (2, None), (3, None)]  # (from 4, not from the start)
    assert [k for k, _ in kv.scan("new")] == ["0", "1", "2", "3", "4"] and kv.get("old", "all") is None


def test_a_contract_step_waits_for_the_release_in_the_other_slot():
    steps = upgrade.Steps()
    ran = counting(steps)
    kv, marker = old_store()
    ctx = upgrade.ServerContext(kv)
    # (the other slot is a release from before step 1: it reads only the old shape)
    got = upgrade.run(steps, "server", ctx, marker, keep_readable_by=0, served_by=0, log=quiet)
    assert got["ran"] == [1, 3] and got["deferred"] == [2] and got["floor"] == 0
    assert kv.get("old", "all") == b"y"  # (still there for the release before)
    st = upgrade.status(steps, marker)
    assert st["deferred"] == [2] and st["pending"] == [] and st["readable_by"] == 0 and st["readable_here"]
    upgrade.check(releases(0)[0], marker)  # (the release before still runs on it)

    # (a server starting never runs a contract step: the last upgrade's limit stands)
    assert upgrade.at_start(ctx, steps, log=quiet)["ran"] == [] and marker.load()["readable_by"] == 0

    # (the next deploy: the release before is this one, which reads the new shape)
    got = upgrade.run(steps, "server", ctx, marker, keep_readable_by=3, served_by=3, log=quiet)
    assert got["ran"] == [2] and got["floor"] == 1 and kv.get("old", "all") is None
    with pytest.raises(upgrade.UpgradeError, match="needs code level 1"):
        upgrade.check(releases(0)[0], marker)  # (now only a newer release goes on from here)
    upgrade.check(releases(1)[0], marker)


def test_steps_run_again_after_an_older_release_served():
    new, ran = releases(3)
    old, _ = releases(1)
    kv, marker = old_store()
    ctx = upgrade.ServerContext(kv)
    upgrade.run(new, "server", ctx, marker, log=quiet)
    assert [n for n, _ in ran] == [1, 1, 1, 2, 3]
    del ran[:]
    assert upgrade.at_start(ctx, new, log=quiet)["ran"] == []  # (nothing new: nothing runs)

    upgrade.at_start(ctx, old, log=quiet)  # (rolled back: the release before serves it)
    assert marker.load()["again"] == [2, 3]
    got = upgrade.at_start(ctx, new, log=quiet)  # (forward again: step 3 may have missed what it wrote)
    assert got["ran"] == [3] and ran == [(3, None)]  # (step 2, a contract step, waits for `upgrade`)
    del ran[:]
    got = upgrade.run(new, "server", ctx, marker, log=quiet)
    assert got["ran"] == [2] and marker.load()["again"] == []

    # (the deploy says so itself: a release from before steps doesn't mark anything)
    del ran[:]
    got = upgrade.run(new, "server", ctx, marker, keep_readable_by=0, served_by=0, log=quiet)
    assert got["ran"] == [1, 3]  # (step 2 was done; it's past what the release before reads, so it isn't redone)
    assert [h[1] for h in marker.load()["history"]][-2:] == [0, 3]


class FakeClient:
    def __init__(self, base, readable_by=None, history=None):
        self.base, self.upgrade_readable_by, self.upgrade_history = base, readable_by, history


def account_steps():
    s = upgrade.Steps()
    ran = []
    s.server(1, "server side")(lambda ctx, c: ran.append(1))
    s.account(2, "reseal in the new shape")(lambda ctx, c: ran.append(2))
    s.account(3, "drop the old copy", contract=True, needs=2)(lambda ctx, c: ran.append(3))
    return s, ran


def test_account_steps_at_unlock(tmp_path):
    steps, ran = account_steps()
    new = FakeClient(tmp_path / "new")
    assert upgrade.upgrade_account(new, None, steps, new=True) is None and ran == []
    assert upgrade.FileMarker(new.base).load()["done"] == [2, 3]

    old = FakeClient(tmp_path / "old", readable_by=1)  # (a server whose other slot is level 1)
    got = upgrade.upgrade_account(old, None, steps, log=quiet)
    assert got["ran"] == [2] and got["deferred"] == [3] and ran == [2]
    assert (tmp_path / "old" / "upgrade.cbor").stat().st_mode & 0o077 == 0
    old.upgrade_readable_by = lambda: None  # (committed)
    assert upgrade.upgrade_account(old, None, steps, log=quiet)["ran"] == [3]
    at = upgrade.FileMarker(old.base).load()["at"]

    # (the server's history: level 1 served it since this account's steps ran, so step 2 runs again)
    del ran[:]
    old.upgrade_history = lambda: [[at - 5, 3], [at + 5, 1], [at + 9, 3]]
    assert upgrade.upgrade_account(old, None, steps, log=quiet)["ran"] == [2, 3] and ran == [2, 3]
    since = upgrade.FileMarker(old.base).load()["at"]
    old.upgrade_history = lambda: [[since - 1, 1]]
    assert upgrade.upgrade_account(old, None, steps, log=quiet)["ran"] == []  # (before it ran again: done)

    # (an account a newer release contracted past this one: refused)
    lower, _ = account_steps()
    lower.steps = lower.steps[:1]
    with pytest.raises(upgrade.UpgradeError):
        upgrade.upgrade_account(old, None, lower, log=quiet)
    # (no account steps, no marker: nothing written into an older account's folder)
    assert upgrade.upgrade_account(FakeClient(tmp_path / "none"), None, upgrade.Steps()) is None
    assert not (tmp_path / "none").exists()


def test_the_command(tmp_path, monkeypatch, capsys):
    steps = upgrade.Steps()
    ran = counting(steps)
    monkeypatch.setattr(upgrade, "STEPS", steps)
    d = tmp_path / "srv"
    assert serve.upgrade_cmd(["upgrade", "--code-level"]) == 0 and capsys.readouterr().out.strip() == "3"
    assert serve.upgrade_cmd(["upgrade", "--dev", str(d)]) == 0  # (no data yet: a new server starts at 3)
    assert serve.upgrade_cmd(["upgrade", "--dev", str(d), "--status"]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["new"] is True

    d.mkdir()
    kv = open_kv(f"sqlite:///{d / 'state.db'}", now_ms)
    kv.put("server", "data_format", b"coulomb-data@1")  # (a server from before steps)
    kv.put("old", "all", b"y")
    assert serve.upgrade_cmd(["upgrade", "--dev", str(d), "--status"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["pending"] == [1, 2, 3] and st["level"] == 3 and st["floor"] == 0 and ran == []

    lock = serve.__dict__["Path"](str(d / "service.key") + ".lock")
    from coulomb.backup import Lock

    with Lock(d / "service.key").take():  # (a running server holds it)
        assert serve.upgrade_cmd(["upgrade", "--dev", str(d)]) == 1
        assert "running" in capsys.readouterr().out and ran == []
    assert lock.exists()

    assert serve.upgrade_cmd(["upgrade", "--dev", str(d), "--keep-readable-by", "0", "--served-by", "0"]) == 0
    out = capsys.readouterr().out
    assert "ran 2 step(s), 1 waiting" in out and "step 2 (drop the old shape) waits" in out
    st = json.loads((serve.upgrade_cmd(["upgrade", "--dev", str(d), "--status"]), capsys.readouterr().out)[1])
    assert st["deferred"] == [2] and st["floor"] == 0 and st["readable_by"] == 0

    assert serve.upgrade_cmd(["upgrade", "--dev", str(d), "--status", "--served-by", "0"]) == 0
    assert json.loads(capsys.readouterr().out)["again"] == [1, 3]  # (`coulomb-switch back` notes it)

    assert serve.upgrade_cmd(["upgrade", "--dev", str(d)]) == 0  # (commit: every step)
    assert kv.get("old", "all") is None
    capsys.readouterr()
    assert serve.upgrade_cmd(["upgrade", "--dev", str(d), "--status"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["done"] == [1, 2, 3] and st["floor"] == 1 and st["pending"] == st["deferred"] == []


def test_a_server_refuses_data_past_its_level(tmp_path, monkeypatch):
    d = tmp_path / "srv"
    serve.build(serve.parse_args(["--dev", str(d)]))  # (new: stamped at this release's level)
    kv = open_kv(f"sqlite:///{d / 'state.db'}", now_ms)
    m = upgrade.KVMarker(kv).load()
    assert m["served"] == upgrade.STEPS.level and m["by"]
    m["floor"] = upgrade.STEPS.level + 1  # (as a newer release's contract step leaves it)
    upgrade.KVMarker(kv).save(m)
    with pytest.raises(SystemExit, match="upgraded by a newer release"):
        serve.build(serve.parse_args(["--dev", str(d)]))
    with pytest.raises(SystemExit, match="upgraded by a newer release"):
        serve.upgrade_at_start(serve.parse_args(["--dev", str(d)]))


def test_a_server_runs_expand_steps_as_it_starts(tmp_path, monkeypatch):
    steps = upgrade.Steps()
    ran = counting(steps)
    monkeypatch.setattr(upgrade, "STEPS", steps)
    d = tmp_path / "srv"
    d.mkdir()
    kv = open_kv(f"sqlite:///{d / 'state.db'}", now_ms)
    kv.put("server", "data_format", b"coulomb-data@1")
    serve.upgrade_at_start(serve.parse_args(["--dev", str(d)]))
    assert [n for n, _ in ran] == [1, 1, 1, 3]  # (not 2: a contract step waits for `coulomb-serve upgrade`)
    assert upgrade.KVMarker(kv).load()["done"] == [1, 3]
    serve.build(serve.parse_args(["--dev", str(d)]))  # (and then it serves)
    serve.upgrade_at_start(types.SimpleNamespace(store="memory:"))  # (in memory: nothing to upgrade)


def test_a_contract_step_stopped_halfway_already_keeps_older_releases_out():
    steps = upgrade.Steps()
    counting(steps)
    kv, marker = old_store()
    ctx = upgrade.ServerContext(kv)

    def halfway(ctx, cursor):
        ctx.kv.delete("old", "all")  # (taken away; then the power goes)
        raise RuntimeError("power cut")

    steps.steps[1] = upgrade.Step(2, "drop the old shape", "server", halfway, contract=True, needs=1)
    with pytest.raises(RuntimeError):
        upgrade.run(steps, "server", ctx, marker, log=quiet)
    assert 2 not in marker.load()["done"] and marker.load()["floor"] == 1
    with pytest.raises(upgrade.UpgradeError, match="needs code level 1"):
        upgrade.check(releases(0)[0], marker)  # (it would find the old shape half gone)


def test_a_trial_runs_the_steps_on_a_copy(tmp_path, monkeypatch, capsys):
    steps = upgrade.Steps()
    ran = counting(steps)
    monkeypatch.setattr(upgrade, "STEPS", steps)
    d = tmp_path / "srv"
    d.mkdir()
    (d / "service.key").write_bytes(b"k")
    kv = open_kv(f"sqlite:///{d / 'state.db'}", now_ms)
    kv.put("server", "data_format", b"coulomb-data@1")
    kv.put("old", "all", b"y")
    from coulomb.backup import Lock

    with Lock(d / "service.key").take():  # (the server runs meanwhile)
        assert serve.upgrade_cmd(["upgrade", "--dev", str(d), "--trial", "--keep-readable-by", "0"]) == 0
    out = capsys.readouterr().out
    assert "trial: level 3: ran 2 step(s) on a copy" in out and "1 waiting" in out and "as it was" in out
    assert [n for n, _ in ran] == [1, 1, 1, 3]  # (they ran, on the copy)
    assert kv.get("new", "0") is None and kv.get("old", "all") == b"y"  # (the store is untouched)
    assert upgrade.KVMarker(kv).load()["done"] == []
    assert [p.name for p in d.iterdir() if p.name.startswith(".upgrade-trial-")] == []  # (the copy is gone)

    def broken(ctx, cursor):
        raise ValueError("a row it didn't expect")

    steps.steps[2] = upgrade.Step(3, "add an index", "server", broken)
    assert serve.upgrade_cmd(["upgrade", "--dev", str(d), "--trial"]) == 1
    out = capsys.readouterr().out
    assert "failed on the copy" in out and "a row it didn't expect" in out
    assert kv.get("old", "all") == b"y" and upgrade.KVMarker(kv).load()["done"] == []
