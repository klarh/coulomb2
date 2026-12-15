"""Upgrading data in place, a step at a time (`coulomb-serve upgrade`), so
that a release can still go back to the one before it.

`DATA_FORMAT` (coulomb.backup) and `ACCOUNT_FORMAT` (coulomb_app.archive)
name a whole way of keeping data: a version that can't read one refuses it,
and moving between them takes archives. Steps are for the changes in
between: numbered, each run once and in order, in batches that can stop
anywhere and go on from where they stopped.

Each step is one of two kinds, as in an expand/contract ("parallel
change") migration:

- expand: adds something (a key, an index, a copy in a new shape) and
  changes nothing that older releases read. A release from before the step
  still runs on the data.
- contract: takes away what only older releases read. `needs` is the
  lowest code level that still reads the data after it: usually the
  number of the expand step that made the new shape, at most the step's
  own number. Releases below it refuse the data (its "floor"). Past a
  contract step the way out of a bad release is forward, to a release that
  fixes it, not a restore (see "Going back" below).

One numbering covers both places data is kept: the server's store
(`server` steps: what the server can read without anyone's key) and each
web account's folder (`account` steps: run when its owner signs in, since
what's sealed with the account's key opens only then). A release's code
level (`Steps.level`) is its last step's number, wherever that step runs.

Every step must be safe to run again (from its start, or from a batch whose
cursor wasn't saved): a release that doesn't know a step may write the old
shape again after it ran, so a step runs again when a release below it
has served the data since (`again`).

The data's marker (the store's "server"/"upgrade"; an account's
`upgrade.cbor`) says where it is:

    {"done": [n, ...],          steps run
     "again": [n, ...],         steps done, but a release below them has served the data since: they run again
     "floor": n,                the highest `needs` of the contract steps done or begun
     "served": n,               the code level of the release that last finished the steps
     "cursor": {"n", "at"},     where an unfinished step stopped (its own position), or None
     "at": ms,                  when the steps last finished
     "readable_by": n | None,   (the store) contract steps wait until this level needn't read the data
     "history": [[ms, n], ...], (the store) which code levels served it, and since when
     "by": version}

Two release slots (deploy/, `coulomb-switch`), after Android and ChromeOS:
the release before stays installed as `previous`, and the deploy upgrades
with `keep_readable_by` its code level, so a contract step that would leave
it unable to read the data waits ("deferred"). If the new release then
fails its health check, the switch goes back to the other slot at once,
with no restore. The deferred steps run at `coulomb-switch commit`, or at
the next deploy (once the release before is one that knows them).

A server starting up (`at_start`) runs the expand steps it finds pending,
and never a contract step: only `coulomb-serve upgrade` runs those. Before
stopping the server, the deploy tries the server's steps on a moment's copy
of the store (`coulomb-serve upgrade --trial`), so a step that fails does
so with nothing changed and the server still running.

Going back: switching slots changes only the code, never the data, so it
rewinds nothing devices rely on. Restoring a backup rewinds the data, and
devices' keys move on without it: a web account's device here would use
its message keys a second time (MLS and pairwise ratchets keep their place
in the sealed state, and an older copy sends from an older place), a
group's sequencer would be behind the epochs its members have reached (they
can't read or post to it until the group is made again, and a member that
was offline could commit a second, different next epoch), and one-time
prekeys already used would be handed out again. So a restore is for losing
the data, not for undoing an upgrade.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import __version__
from .codec import CodecError, decode, encode

DONE = None  # (what a step's batch returns when the step is finished)
HISTORY_MAX = 64  # (entries kept in the store's history of serving levels)
SERVER, ACCOUNT = "server", "account"


class UpgradeError(Exception):
    pass


@dataclass(frozen=True)
class Step:
    """One numbered step. `run(ctx, cursor)` does one batch: from `cursor`
    (None at the start) to the cursor it returns, or DONE when it's
    finished. A cursor is the step's own (anything coulomb.codec encodes);
    it's saved after each batch."""

    n: int
    name: str
    where: str  # SERVER or ACCOUNT
    run: Callable
    contract: bool = False
    needs: int = 0  # (contract) the lowest code level that reads the data after it


class Steps:
    """The steps a release knows, numbered 1, 2, 3, … in the order they run.

        STEPS = Steps()

        @STEPS.server(1, "index posts by tag")
        def _(ctx, cursor):
            ...  # one batch from cursor
            return next_cursor_or_DONE

        @STEPS.account(2, "drop the old tag list", contract=True, needs=1)
        def _(ctx, cursor): ...
    """

    def __init__(self):
        self.steps: list[Step] = []

    def add(self, step: Step):
        if step.n != len(self.steps) + 1:
            raise ValueError(f"step {step.n}: steps are numbered 1, 2, 3, … in order (next is {len(self.steps) + 1})")
        if step.where not in (SERVER, ACCOUNT):
            raise ValueError(f"step {step.n}: where is {SERVER!r} or {ACCOUNT!r}")
        if step.contract and not 1 <= step.needs <= step.n:
            raise ValueError(f"step {step.n}: a contract step needs a level from 1 to its own number")
        if not step.contract and step.needs:
            raise ValueError(f"step {step.n}: only a contract step raises the level the data needs")
        self.steps.append(step)

    def _adder(self, where: str, n: int, name: str, contract: bool, needs: int | None):
        def add(fn):
            self.add(Step(n, name, where, fn, contract, (n if needs is None else needs) if contract else 0))
            return fn

        return add

    def server(self, n: int, name: str, contract: bool = False, needs: int | None = None):
        return self._adder(SERVER, n, name, contract, needs)

    def account(self, n: int, name: str, contract: bool = False, needs: int | None = None):
        return self._adder(ACCOUNT, n, name, contract, needs)

    @property
    def level(self) -> int:
        """This release's code level: its last step's number (0: none)."""
        return len(self.steps)

    def of(self, where: str) -> list[Step]:
        return [s for s in self.steps if s.where == where]

    def floor_of(self, where: str) -> int:
        """The floor of data with every one of `where`'s steps done."""
        return max((s.needs for s in self.of(where) if s.contract), default=0)


# This release's steps. (None yet: the first is step 1.)
STEPS = Steps()


# --- markers -------------------------------------------------------------------------------


def _blank() -> dict:
    return {"done": [], "again": [], "floor": 0, "served": 0, "cursor": None, "at": 0, "readable_by": None,
            "history": [], "by": None}


def _clean(m) -> dict:
    out = _blank()
    if isinstance(m, dict):
        out.update({k: v for k, v in m.items() if k in out})
    return out


class KVMarker:
    """The server's marker, in its store (`coulomb.kv`)."""

    NS, KEY = "server", "upgrade"

    def __init__(self, kv):
        self.kv = kv

    def exists(self) -> bool:
        return self.kv.get(self.NS, self.KEY) is not None

    def load(self) -> dict:
        return _clean(self.kv.getc(self.NS, self.KEY))

    def save(self, m: dict):
        self.kv.putc(self.NS, self.KEY, m)


class FileMarker:
    """An account's marker, a file in its folder (written whole: `coulomb.durable`)."""

    NAME = "upgrade.cbor"

    def __init__(self, folder):
        self.path = Path(folder) / self.NAME

    def exists(self) -> bool:
        return self.path.exists()

    def load(self) -> dict:
        try:
            return _clean(decode(self.path.read_bytes()))
        except FileNotFoundError:
            return _blank()
        except CodecError:
            raise UpgradeError(f"{self.path} is damaged") from None

    def save(self, m: dict):
        from .durable import write_atomic

        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(self.path, encode(m), 0o600)


def now_ms() -> int:
    return int(time.time() * 1000)


def stamp_new(steps: Steps, where: str, marker, clock=now_ms):
    """New data (a new store, a new account): every step is moot, so it's at
    this release's level from the start. (Data with no marker that isn't
    new is from before steps: level 0, and every step runs.)"""
    m = _blank()
    m.update(done=[s.n for s in steps.of(where)], floor=steps.floor_of(where), served=steps.level,
             at=clock(), by=__version__)
    if where == SERVER:
        m["history"] = [[clock(), steps.level]]
    marker.save(m)


def check(steps: Steps, marker, what: str = "this server's data"):
    """Refuse data a newer release has contracted past this one's code level."""
    m = marker.load()
    if m["floor"] > steps.level:
        raise UpgradeError(
            f"{what} was upgraded by a newer release: it needs code level {m['floor']}, and this release "
            f"is level {steps.level} ({__version__}). Run the newer release, or one that fixes it")
    return m


def mark_served(m: dict, level: int):
    """A release at `level` has served the data: the steps above it that were done run again."""
    m["again"] = sorted(set(m["again"]) | {n for n in m["done"] if n > level})


def served_since(history: list, at: int) -> int | None:
    """The lowest code level the store's history says served at or after `at`."""
    levels = [n for t, n in history if t >= at]
    return min(levels) if levels else None


# --- running -------------------------------------------------------------------------------


def plan(steps: Steps, where: str, m: dict, keep_readable_by: int | None = None, expand_only: bool = False):
    """(to run, deferred): the steps of `where` that run now, in order, and the
    contract steps that wait (`keep_readable_by`: a release at that level must
    still read the data; `expand_only`: no contract step runs)."""
    done, again = set(m["done"]), set(m["again"])
    todo, deferred = [], []
    for s in steps.of(where):
        if s.n in done and s.n not in again:
            continue  # (done, and nothing that didn't know it has served the data since)
        if s.contract and (expand_only or (keep_readable_by is not None and s.needs > keep_readable_by)):
            if s.n not in done:
                deferred.append(s)
            continue
        todo.append(s)
    return todo, deferred


def run(steps: Steps, where: str, ctx, marker, keep_readable_by: int | None = None, served_by: int | None = None,
        expand_only: bool = False, budget_s: float | None = None, log: Callable = print,
        clock: Callable = now_ms, served_history: list | None = None) -> dict:
    """Run what's pending of `where`'s steps on the data behind `marker`.

    served_by: a code level that has served the data (or is about to:
    the release in the other slot), whatever the marker says.
    served_history: (an account) the store's history: a level that served
    the server since the account's steps last finished counts as served_by.
    budget_s: stop between batches after this long (the rest goes on next time).

    Returns {"ran": [n], "deferred": [n], "finished": bool, "level", "floor"}."""
    m = check(steps, marker)
    for low in (served_by, served_since(served_history, m["at"]) if served_history else None):
        if low is not None:
            mark_served(m, low)
    if where == SERVER:
        if served_by is not None:
            m["history"] = (m["history"] + [[clock(), served_by]])[-HISTORY_MAX:]
        if not expand_only:  # (a server starting leaves it as the last upgrade set it)
            m["readable_by"] = keep_readable_by
    marker.save(m)
    todo, deferred = plan(steps, where, m, keep_readable_by, expand_only)
    started, ran = time.monotonic(), []
    report = {"ran": ran, "deferred": [s.n for s in deferred], "finished": False, "level": steps.level}
    for s in todo:
        cur = m["cursor"]
        cursor = cur["at"] if isinstance(cur, dict) and cur.get("n") == s.n else None
        if cur is not None and cursor is None:
            m["cursor"] = None  # (a stopped step that isn't next any more: it starts over when it is)
        log(f"upgrade: step {s.n} ({s.name}){' from where it stopped' if cursor is not None else ''}")
        if s.contract and m["floor"] < s.needs:
            m["floor"] = s.needs  # (before its first batch: stopped halfway, it has already taken things away)
            marker.save(m)
        while True:
            if budget_s is not None and time.monotonic() - started >= budget_s:
                marker.save(m)
                log(f"upgrade: stopped for now in step {s.n}: run it again to go on")
                report["floor"] = m["floor"]
                return report
            cursor = s.run(ctx, cursor)
            if cursor is DONE:
                break
            m["cursor"] = {"n": s.n, "at": cursor}
            marker.save(m)
        m["done"] = sorted(set(m["done"]) | {s.n})
        m["again"] = [n for n in m["again"] if n != s.n]
        m["cursor"] = None
        marker.save(m)
        ran.append(s.n)
    mark_served(m, steps.level)  # (an older release than the one that did them: they run again later)
    m.update(served=steps.level, at=clock(), by=__version__)
    if where == SERVER:
        m["history"] = (m["history"] + [[clock(), steps.level]])[-HISTORY_MAX:]
    marker.save(m)
    for s in deferred:
        log(f"upgrade: step {s.n} ({s.name}) waits: releases below level {s.needs} couldn't read the data "
            "after it (coulomb-switch commit, or the next upgrade, runs it)")
    report.update(finished=True, floor=m["floor"])
    return report


def status(steps: Steps, marker) -> dict:
    """What `coulomb-serve upgrade --status` prints."""
    m = marker.load()
    todo, deferred = plan(steps, SERVER, m, m["readable_by"])
    return {"level": steps.level, "by": __version__, "floor": m["floor"], "done": m["done"],
            "again": m["again"], "served": m["served"], "pending": [s.n for s in todo], "deferred": [s.n for s in deferred],
            "readable_by": m["readable_by"], "stopped_in": (m["cursor"] or {}).get("n"),
            "readable_here": m["floor"] <= steps.level}


# --- the server ----------------------------------------------------------------------------


class ServerContext:
    """What a server step works on: the store (`kv`, opened; `store`, its URL),
    the server's key file, and the web front end's accounts folder (None
    without one). Account folders hold sealed things: what a server step can
    change there is only what's in the clear (an account step does the rest)."""

    def __init__(self, kv, store: str = "", key: str | None = None, web_dir: str | None = None):
        self.kv, self.store, self.key = kv, store, key
        self.web_dir = Path(web_dir) if web_dir else None


def server_marker(kv, steps: Steps | None = None) -> KVMarker:
    """The store's marker, after checking its data format (coulomb.backup):
    a new store is stamped as at this release's level."""
    from .backup import check_format

    marker = KVMarker(kv)
    if check_format(kv) and not marker.exists():
        stamp_new(steps or STEPS, SERVER, marker)
    return marker


def at_start(ctx: ServerContext, steps: Steps | None = None, log: Callable = print) -> dict:
    """(A server starting, holding its lock.) Run the pending expand steps (no
    contract step: those are `coulomb-serve upgrade`'s), and note that this
    release serves the data from now."""
    steps = steps or STEPS
    marker = server_marker(ctx.kv, steps)
    m = marker.load()
    return run(steps, SERVER, ctx, marker, keep_readable_by=m["readable_by"], expand_only=True, log=log)


# --- accounts ------------------------------------------------------------------------------


class AccountContext:
    """What an account step works on: the account's client (coulomb_app's
    Controller, unlocked) and its vault."""

    def __init__(self, client, vault):
        self.client, self.vault = client, vault
        self.base = Path(client.base)


def _stderr(msg: str):
    import sys

    print(msg, file=sys.stderr, flush=True)


def upgrade_account(client, vault, steps: Steps | None = None, new: bool = False, log: Callable = _stderr
                    ) -> dict | None:
    """(At unlock.) Run what's pending of the account steps. `client` may set
    `upgrade_readable_by` (contract steps that would leave a release at that
    level unable to read the account wait) and `upgrade_history` (the
    server's history of serving levels: a hosted account isn't opened by an
    older release without the server knowing). A new account (no identity
    yet, no marker) is stamped as at this release's level. (Either may be a
    function, asked at each unlock.)"""
    steps = steps or STEPS
    marker = FileMarker(client.base)
    if not marker.exists():
        if new:
            stamp_new(steps, ACCOUNT, marker)
            return None
        if not steps.of(ACCOUNT):
            return None  # (nothing to run, and nothing to write into an older account's folder yet)
    history, readable_by = (getattr(client, x, None) for x in ("upgrade_history", "upgrade_readable_by"))
    history = history() if callable(history) else history
    readable_by = readable_by() if callable(readable_by) else readable_by
    return run(steps, ACCOUNT, AccountContext(client, vault), marker, keep_readable_by=readable_by,
               served_history=history, log=log)
