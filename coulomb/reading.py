"""Who and what a device reads (design C.X.4): declared by each app, kept
by the core.

An app declares its reads, and the core does the rest. Each app (a
*reader*) says:

    wants()  -> {iid: Want}   whom it needs read, where, and what of them
    of(iid)  -> [Selection]   what it reads of anyone read, for any reason
                              (a pair's message tags exist for every peer)
    upkeep()                  its work after a read (receiving, building...)

`plan` merges what every reader declares into one subscription per person:
the union of their selections, private unless some app reads them in
public (a public follow), quiet (read only when something says there's
news: a room's log) only if every app that wants them says so. `reconcile`
brings the store's subscriptions in line with the plan, and `sync` reads,
lets each reader keep up, and reads at once whoever that brought in (a
circle joined, a group's members).

A reader whose state is in the private tier raises `Locked` while it's
locked: what it declared before is kept as it is, and only what the others
add is new.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from .codec import encode
from .store import Store
from .sync import ALL, Selection, subscriptions
from .sync import follow as core_follow
from .sync import unfollow as core_unfollow


@dataclass
class Want:
    """One app's reason to read someone."""

    locations: list[str] = field(default_factory=list)
    selections: list[Selection] = field(default_factory=list)
    private: bool = True  # (read for this app only: the subscription itself is a secret)
    quiet: bool = False  # (read only when something says there's news, or when asked)


_ALL = encode(ALL.to_cbor())


def canonical(sels: Iterable[Selection]) -> list[Selection]:
    """Selections without repeats, in one order (so the same set compares
    equal however it was declared); everything (`ALL`) covers the rest."""
    seen = {encode(s.to_cbor()): s for s in sels}
    if _ALL in seen:
        return [ALL]
    return [seen[k] for k in sorted(seen)]


def _locked(fn: Callable, default):
    from .repo import Locked

    try:
        return fn()
    except Locked:
        return default


def plan(readers: Iterable, also: dict[bytes, list[str]] | None = None, me: bytes | None = None) \
        -> tuple[dict[bytes, Want], bool]:
    """(one merged Want per person every reader declares -- and `also`'s,
    with their `of` selections; whether a reader was locked out)."""
    readers = list(readers)
    merged: dict[bytes, list[Want]] = {i: [Want(list(locs))] for i, locs in (also or {}).items()}
    locked = False
    for r in readers:
        got = _locked(r.wants, None)
        if got is None:
            locked = True
            continue
        for iid, w in got.items():
            merged.setdefault(iid, []).append(w)
    merged.pop(me, None)
    out = {}
    for iid, ws in merged.items():
        sels = [s for w in ws for s in w.selections]
        for r in readers:
            sels += _locked(lambda r=r: r.of(iid), [])
        declared = [w for w in ws if w.selections or w.locations]
        out[iid] = Want(next((list(w.locations) for w in ws if w.locations), []), canonical(sels),
                        all(w.private for w in declared), bool(declared) and all(w.quiet for w in declared))
    return out, locked


def reconcile(store: Store, wanted: dict[bytes, Want], locked: bool = False) -> set[bytes]:
    """The store's subscriptions as planned: new ones made, changed ones
    changed, those no reader wants dropped (not while a reader is locked
    out: theirs are kept as they are). Returns who was (re)subscribed."""
    subs, changed = subscriptions(store), set()
    for iid, w in wanted.items():
        cur = subs.get(iid)
        if locked and cur is not None:
            continue
        if not w.locations and cur is None:
            continue
        if cur is None or canonical(cur["selections"]) != w.selections or cur["private"] != w.private:
            core_follow(store, iid, cur["locations"] if cur else w.locations, w.selections, private=w.private)
            changed.add(iid)
    if not locked:
        for iid in set(subs) - set(wanted):
            core_unfollow(store, iid)
    return changed


def sync(store: Store, readers: list, read: Callable[[set], dict], only: Iterable[bytes] | None = None,
         me: bytes | None = None) -> dict:
    """Subscriptions as planned; everyone read (`read(skip)`: but the quiet,
    and, given `only`, everyone else); each reader's upkeep; then, at once,
    whoever that brought in. Returns the read's reports."""
    wanted, locked = plan(readers, me=me)
    reconcile(store, wanted, locked)
    quiet = {i for i, w in wanted.items() if w.quiet}
    if only is not None:
        quiet |= set(subscriptions(store)) - set(only)
    reps = read(quiet)
    for r in readers:
        _locked(r.upkeep, None)
    after, locked = plan(readers, me=me)
    again = (reconcile(store, after, locked) | (set(after) - set(wanted))) & set(subscriptions(store))
    if again:  # (joined something: a circle's tags, a group's members -- read now)
        reps.update(read(set(subscriptions(store)) - again))
        for r in readers:
            _locked(r.upkeep, None)
    from .keep import keep_public

    keep_public(store, store._now())  # (others' images past what this device keeps: dropped)
    return reps
