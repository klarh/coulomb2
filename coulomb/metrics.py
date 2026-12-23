"""Lightweight metrics: counters and latency histograms, in this process's memory.

Where the time goes -- bucket requests, publish rounds, requests, waiting for
a store's write lock -- counted as it happens, at the cost of a dict update:

    with metrics.timed("bucket", op="PUT"):
        ...
    metrics.count("bucket.bytes", len(data), op="PUT")
    metrics.gauge("spool.pending", lambda: n)   # (read when a snapshot is taken)

A process writes a `snapshot()` to the server's store now and then
(`publish_to`), so the snapshots of every process (each worker of a
`--workers` server) can be merged (`merge`) and read without reaching into any
of them: `coulomb-serve stats` prints a summary (`summary`), and
`--metrics-listen` serves them in Prometheus's text format (`prometheus`).

Finite whatever the load: a histogram is a fixed set of buckets (an observation
adds to one, it isn't kept), so memory goes with the number of label sets, not
with how much is measured -- and labels are kinds (a route, an operation, a
status class), never what a reader names; MAX_SERIES per name caps them anyway.
Counts run from the process's start (as Prometheus expects: it takes the
differences). In the store: one snapshot per process, written over every
EVERY_S, gone TTL_MS after the process is.
"""

from __future__ import annotations

import bisect
import contextlib
import json
import os
import threading
import time

BOUNDS_MS = (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 30000, 60000)  # (then +inf)
NS = "metrics"  # (the store's namespace: one snapshot per process)
EVERY_S = 10
TTL_MS = 120_000  # (a process gone: its snapshot goes with it)

MAX_SERIES = 200  # label sets per name, past which new ones count as {"labels": "other"}
HISTORY_MIN = 60  # the last hour, by the minute, of these (all their labels together):
TRACKED = ("request", "request.5xx", "bucket", "publish.push", "db.lock_wait", "home.read",
           "spool.pending", "spool.oldest_s", "accounts.open", "account.open", "sync", "sync.late",
           "sync.late_s", "memory.mb", "disk.free_gb", "pages.waiting", "limited")
# Gauges merged across processes: by default the largest (each reads the same shared state); these
# are each process's own (its accounts, its memory), added; these, the smallest (the worst off)
SUMMED = frozenset(("accounts.open", "accounts.closed", "pages.waiting", "memory.mb"))
LEAST = frozenset(("disk.free_gb",))

WHO = f"{os.uname().nodename}-{os.getpid()}"  # (this process, among the snapshots)
_lock = threading.Lock()
_series: dict[str, int] = {}  # name -> label sets kept
_minutes: dict[str, dict[int, list]] = {}  # tracked name -> {minute: [n, sum]} (a gauge: [1, last value])


def _track(name: str, n: float, total: float, last: bool = False) -> None:
    """(called with _lock)"""
    m = int(time.time() // 60)
    d = _minutes.setdefault(name, {})
    row = d.get(m)
    if row is None:
        row = d[m] = [0, 0.0]
        for old in [k for k in d if k <= m - HISTORY_MIN]:
            del d[old]
    if last:
        row[0], row[1] = 1, total
    else:
        row[0] += n
        row[1] += total
_counters: dict[tuple, float] = {}
_hists: dict[tuple, list] = {}  # key -> [count per bound..., +inf, sum ms, n]
_gauges: dict[tuple, object] = {}


def _key(name: str, labels: dict) -> tuple:
    return (name, tuple(sorted((k, str(v)) for k, v in labels.items())))


OTHER = (("labels", "other"),)


def _kept(table: dict, k: tuple) -> tuple:
    """`k`, or its name's overflow key once it has MAX_SERIES label sets (called with _lock)."""
    if k in table or not k[1]:
        return k
    n = _series.get(k[0], 0)
    if n >= MAX_SERIES:
        return (k[0], OTHER)
    _series[k[0]] = n + 1
    return k


def count(name: str, n: float = 1, **labels) -> None:
    k = _key(name, labels)
    with _lock:
        k = _kept(_counters, k)
        _counters[k] = _counters.get(k, 0) + n
        if name in TRACKED:
            _track(name, n, 0.0)


def observe(name: str, ms: float, **labels) -> None:
    """One duration (milliseconds), into the histogram `name`."""
    k = _key(name, labels)
    i = bisect.bisect_left(BOUNDS_MS, ms)
    with _lock:
        k = _kept(_hists, k)
        h = _hists.get(k)
        if h is None:
            h = _hists[k] = [0] * (len(BOUNDS_MS) + 1) + [0.0, 0]
        h[i] += 1
        h[-2] += ms
        h[-1] += 1
        if name in TRACKED:
            _track(name, 1, ms)


@contextlib.contextmanager
def timed(name: str, **labels):
    """Time the block into `name`; one that raises counts as `name.errors` too."""
    t = time.perf_counter()
    try:
        yield
    except BaseException:
        count(name + ".errors", **labels)
        raise
    finally:
        observe(name, (time.perf_counter() - t) * 1000, **labels)


_waits = threading.local()


def waiting() -> None:
    """This request waits on purpose (a long poll): it's timed apart from the others."""
    _waits.on = True


def took_wait() -> bool:
    """(and clears it: for the next request on this thread)"""
    on = getattr(_waits, "on", False)
    _waits.on = False
    return on


def gauge(name: str, fn, **labels) -> None:
    """A value read when a snapshot is taken (`fn()`; a number). Registered again: replaced."""
    with _lock:
        _gauges[_key(name, labels)] = fn


def limited(kind: str) -> None:
    """Something refused for going past a limit (`kind`: which: "search", "signin", ...)."""
    count("limited", kind=kind)


def _memory_mb() -> float | None:
    """This process's resident memory (Linux's /proc; elsewhere not shown)."""
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20
    except (OSError, ValueError, IndexError):
        return None


def reset() -> None:
    with _lock:
        _counters.clear()
        _hists.clear()
        _series.clear()
        _minutes.clear()
        _gauges.clear()


def snapshot() -> dict:
    """This process's values: {"counters", "hists", "gauges": [[name, labels, value]...], "at"}."""
    with _lock:
        counters = [[n, dict(lb), v] for (n, lb), v in _counters.items()]
        hists = [[n, dict(lb), list(h)] for (n, lb), h in _hists.items()]
        fns = list(_gauges.items())
    gauges = []
    for (n, lb), fn in fns:
        try:
            v = fn()
        except Exception:  # noqa: BLE001, S112 -- a gauge that can't be read now isn't shown
            continue
        if v is not None:
            gauges.append([n, dict(lb), float(v)])
    with _lock:
        for n, _, v in gauges:
            if n in TRACKED:
                _track(n, 1, v, last=True)
        minutes = {n: [[m, *row] for m, row in sorted(d.items())] for n, d in _minutes.items()}
    return {"counters": counters, "hists": hists, "gauges": gauges, "at": int(time.time() * 1000),
            "bounds": list(BOUNDS_MS), "who": WHO, "minutes": minutes}


def _merged(name: str, a: float | None, b: float) -> float:
    if a is None:
        return b
    return a + b if name in SUMMED else min(a, b) if name in LEAST else max(a, b)


def merge(snaps: list[dict]) -> dict:
    """Several processes' snapshots as one: counters and histograms added; gauges, the
    largest (each process reads the same shared state: the spool's queue, say)."""
    counters: dict[tuple, float] = {}
    hists: dict[tuple, list] = {}
    gauges: dict[tuple, float] = {}
    for s in snaps:
        for n, lb, v in s.get("counters", []):
            k = _key(n, lb)
            counters[k] = counters.get(k, 0) + v
        for n, lb, h in s.get("hists", []):
            k = _key(n, lb)
            if k in hists:
                hists[k] = [a + b for a, b in zip(hists[k], h, strict=True)]
            else:
                hists[k] = list(h)
        for n, lb, v in s.get("gauges", []):
            k = _key(n, lb)
            gauges[k] = _merged(n, gauges.get(k), v)
    minutes: dict[str, dict[int, list]] = {}
    for s in snaps:
        for n, rows in (s.get("minutes") or {}).items():
            d = minutes.setdefault(n, {})
            gauge = any(g[0] == n for g in s.get("gauges", []))
            for m, c, total in rows:
                if m in d:
                    d[m] = [1, _merged(n, d[m][1], total)] if gauge else [d[m][0] + c, d[m][1] + total]
                else:
                    d[m] = [c, total]
    return {"minutes": {n: [[m, *r] for m, r in sorted(d.items())] for n, d in minutes.items()},"counters": [[n, dict(lb), v] for (n, lb), v in sorted(counters.items())],
            "hists": [[n, dict(lb), h] for (n, lb), h in sorted(hists.items())],
            "gauges": [[n, dict(lb), v] for (n, lb), v in sorted(gauges.items())],
            "processes": len(snaps), "bounds": list(BOUNDS_MS)}


# --- in the server's store ---------------------------------------------------------------------

def publish_to(kv, who: str | None = None, every_s: float = EVERY_S) -> threading.Thread:
    """Write this process's snapshot to `kv` every `every_s` seconds (a daemon thread)."""
    who = who or WHO
    gauge("memory.mb", _memory_mb)

    def run():
        while True:
            write(kv, who)
            time.sleep(every_s)

    t = threading.Thread(target=run, name="metrics", daemon=True)
    t.start()
    return t


def write(kv, who: str = WHO) -> None:
    try:
        kv.put(NS, who, json.dumps(snapshot()).encode(), TTL_MS)  # (JSON: it has fractions)
    except Exception:  # noqa: BLE001, S110 -- metrics never get in the way
        pass


def read(kv, live: dict | None = None) -> dict:
    """Every process's latest snapshot, merged (`live`: this process's own, current, instead
    of the one it last wrote)."""
    snaps = [json.loads(v) for _, v in kv.scan(NS)]
    if live is not None:
        snaps = [s for s in snaps if s.get("who") != live.get("who")] + [live]
    return merge(snaps)


# --- shown --------------------------------------------------------------------------------------

def _labels(lb: dict) -> str:
    if not lb:
        return ""
    return "{" + ",".join(f'{k}="{v}"'.replace("\n", " ") for k, v in sorted(lb.items())) + "}"


def _metric(name: str) -> str:
    return "coulomb_" + "".join(c if c.isalnum() else "_" for c in name)


def prometheus(snap: dict) -> str:
    """Prometheus's text format (histograms in seconds, as it expects)."""
    bounds = snap.get("bounds") or BOUNDS_MS
    out, typed = [], set()
    for n, lb, v in snap["counters"]:
        m = _metric(n) + "_total"
        if m not in typed:
            out.append(f"# TYPE {m} counter")
            typed.add(m)
        out.append(f"{m}{_labels(lb)} {v:g}")
    for n, lb, v in snap["gauges"]:
        m = _metric(n)
        if m not in typed:
            out.append(f"# TYPE {m} gauge")
            typed.add(m)
        out.append(f"{m}{_labels(lb)} {v:g}")
    for n, lb, h in snap["hists"]:
        m = _metric(n) + "_seconds"
        if m not in typed:
            out.append(f"# TYPE {m} histogram")
            typed.add(m)
        cum = 0
        for b, c in zip([*bounds, None], h[:len(bounds) + 1], strict=True):
            cum += c
            le = "+Inf" if b is None else f"{b / 1000:g}"
            out.append(f"{m}_bucket{_labels({**lb, 'le': le})} {cum}")
        out.append(f"{m}_sum{_labels(lb)} {h[-2] / 1000:g}")
        out.append(f"{m}_count{_labels(lb)} {h[-1]}")
    return "\n".join(out) + "\n"


def quantile(h: list, q: float, bounds=BOUNDS_MS) -> float:
    """An estimate (ms) from a histogram: the bound the q-th observation falls under."""
    n = h[-1]
    if not n:
        return 0.0
    want, cum = q * n, 0
    for i, c in enumerate(h[:len(bounds) + 1]):
        cum += c
        if cum >= want:
            return float(bounds[i]) if i < len(bounds) else float("inf")
    return float("inf")


def summary(snap: dict) -> str:
    """A table for people: each timing's count, mean, p50 and p95; then counters and gauges."""
    bounds = snap.get("bounds") or BOUNDS_MS
    lines = []
    if snap["hists"]:
        lines.append(f"{'timing':44} {'count':>8} {'mean ms':>9} {'p50 ≤':>7} {'p95 ≤':>7}")
        for n, lb, h in snap["hists"]:
            label = n + (" " + " ".join(f"{k}={v}" for k, v in sorted(lb.items())) if lb else "")
            mean = h[-2] / h[-1] if h[-1] else 0
            p50, p95 = quantile(h, .5, bounds), quantile(h, .95, bounds)
            lines.append(f"{label[:44]:44} {h[-1]:>8} {mean:>9.1f} {p50:>7g} {p95:>7g}")
    for title, rows in (("counter", snap["counters"]), ("gauge", snap["gauges"])):
        if rows:
            lines.append(f"\n{title:44} {'value':>8}")
            for n, lb, v in rows:
                label = n + (" " + " ".join(f"{k}={v}" for k, v in sorted(lb.items())) if lb else "")
                lines.append(f"{label[:44]:44} {v:>8g}")
    return "\n".join(lines) if lines else "(nothing measured yet)"
