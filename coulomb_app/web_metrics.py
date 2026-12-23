"""The server's numbers, for its owners and admins (Moderation → Server): the last
hour, a minute at a time, of what most often holds things up (coulomb.metrics:
TRACKED), then every timing and count since each process started.

Drawn here, with no script: one measure per chart (small multiples, one axis
each), in the page's accent; a point's value on hover (an SVG title)."""

from __future__ import annotations

import time

from coulomb import metrics

from .webpage import _e

W, H, PAD = 240, 48, 2

# (title, tracked name, "rate": per minute | "mean": ms per observation | "value": a gauge, unit)
CHARTS = (
    ("Requests", "request", "rate", "/min"),
    ("Request time", "request", "mean", "ms"),
    ("Server errors", "request.5xx", "rate", "/min"),
    ("Bucket requests", "bucket", "rate", "/min"),
    ("Bucket time", "bucket", "mean", "ms"),
    ("Publishing", "publish.push", "mean", "ms"),
    ("Store lock wait", "db.lock_wait", "mean", "ms"),
    ("Reads from sites", "home.read", "rate", "/min"),
    ("Waiting to upload", "spool.pending", "value", ""),
    ("Oldest upload", "spool.oldest_s", "value", "s"),
    ("Accounts open", "accounts.open", "value", ""),
    ("Accounts opened", "account.open", "rate", "/min"),
    ("Opening an account", "account.open", "mean", "ms"),
    ("Syncs late", "sync.late", "value", ""),
    ("Latest sync", "sync.late_s", "value", "s late"),
    ("Sync time", "sync", "mean", "ms"),
    ("Pages waiting", "pages.waiting", "value", ""),
    ("Refused by limits", "limited", "rate", "/min"),
    ("Memory", "memory.mb", "value", "MB"),
    ("Disk free", "disk.free_gb", "value", "GB"),
)
CSS = (
    ".charts{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:.8rem;margin:.6rem 0 1.4rem}"
    ".chart{border:1px solid var(--line);border-radius:8px;padding:.5rem .6rem;background:var(--card)}"
    ".chart h3{margin:0;font-size:.8rem;font-weight:500;color:var(--muted)}"
    ".chart .now{font-size:1.25rem;font-variant-numeric:tabular-nums}.chart .now small{color:var(--muted);font-size:.75rem}"
    ".chart svg{display:block;width:100%;height:48px}.chart .base{stroke:var(--line);stroke-width:1}"
    ".chart .line{fill:none;stroke:var(--accent);stroke-width:2;stroke-linejoin:round;stroke-linecap:round;"
    "vector-effect:non-scaling-stroke}.chart rect.line{fill:var(--accent);stroke:none}"
    ".chart .hit{fill:transparent}.chart .hit:hover{fill:var(--line);opacity:.5}"
    ".chart .axis{display:flex;justify-content:space-between;color:var(--muted);font-size:.7rem}"
    "table.timings{border-collapse:collapse;width:100%;font-size:.85rem;font-variant-numeric:tabular-nums}"
    "table.timings th,table.timings td{padding:.25rem .5rem;border-bottom:1px solid var(--line);text-align:right}"
    "table.timings th:first-child,table.timings td:first-child{text-align:left}"
    "table.timings th{color:var(--muted);font-weight:500}"
    "svg.dist{width:96px;height:18px;vertical-align:middle}svg.dist rect{fill:var(--accent);opacity:.8}"
)


def _fmt(v: float) -> str:
    if v >= 100:
        return f"{v:,.0f}"
    return f"{v:.1f}".rstrip("0").rstrip(".") if v else "0"


def _series(rows: list, how: str, now_min: int) -> list[float | None]:
    """The last HISTORY_MIN minutes, oldest first (None: nothing that minute)."""
    by = {m: (c, total) for m, c, total in rows}
    first = min(by, default=now_min)
    out: list[float | None] = []
    for m in range(now_min - metrics.HISTORY_MIN + 1, now_min + 1):
        c, total = by.get(m, (0, 0.0))
        if m < first:  # (before it was measured: not zero, unknown)
            out.append(None)
        elif how == "rate":
            out.append(float(c))
        elif how == "mean":
            out.append(total / c if c else None)
        else:
            out.append(total if m in by else None)
    return out


def _chart(title: str, unit: str, vals: list[float | None], now_min: int) -> str:
    have = [v for v in vals if v is not None]
    top = max(have) if have else 0
    top = top or 1
    step = W / (len(vals) - 1)

    def y(v):
        return PAD + (H - 2 * PAD) * (1 - v / top)

    lines, run = [], []
    for i, v in enumerate(vals):
        if v is None:
            if run:
                lines.append(run)
            run = []
        else:
            run.append(f"{i * step:.1f},{y(v):.1f}")
    if run:
        lines.append(run)
    paths = "".join(f"<polyline class=line points='{' '.join(r)}'/>" if len(r) > 1 else
                    f"<rect class=line x='{float(r[0].split(',')[0]) - 2:.1f}' y='{float(r[0].split(',')[1]) - 1:.1f}' "
                    "width='4' height='2'/>" for r in lines)
    hits = "".join(
        f"<rect class=hit x='{max(0, i * step - step / 2):.1f}' y=0 width='{step:.1f}' height={H}>"
        f"<title>{time.strftime('%H:%M', time.localtime((now_min - len(vals) + 1 + i) * 60))}: "
        f"{'—' if v is None else _fmt(v) + (' ' + unit if unit else '')}</title></rect>"
        for i, v in enumerate(vals))
    last = next((v for v in reversed(vals) if v is not None), None)
    now = "—" if last is None else _fmt(last)
    return (f"<div class=chart><h3>{_e(title)}</h3><div class=now>{now} <small>{_e(unit)}</small></div>"
            f"<svg viewBox='0 0 {W} {H}' preserveAspectRatio=none role=img aria-label='{_e(title)}, the last hour'>"
            f"<line class=base x1='0' y1='{H - 0.5}' x2='{W}' y2='{H - 0.5}'/>{paths}{hits}</svg>"
            f"<div class=axis><span>−60 min</span><span>max {_fmt(top if have else 0)}</span><span>now</span></div></div>")


def _dist(h: list, bounds) -> str:
    """A timing's histogram, as small bars (one per bound, then over the last)."""
    counts = h[:len(bounds) + 1]
    top = max(counts) or 1
    n = len(counts)
    bw = 96 / n
    bars = "".join(f"<rect x='{i * bw + 0.5:.1f}' y='{18 - max(1, 18 * c / top) if c else 18:.1f}' "
                   f"width='{bw - 1:.1f}' height='{max(1, 18 * c / top) if c else 0:.1f}'>"
                   f"<title>≤ {bounds[i] if i < len(bounds) else '∞'} ms: {c}</title></rect>"
                   for i, c in enumerate(counts))
    return f"<svg class=dist viewBox='0 0 96 18' preserveAspectRatio=none role=img aria-label=distribution>{bars}</svg>"


def _label(n: str, lb: dict) -> str:
    return _e(n + (" " + " ".join(f"{k}={v}" for k, v in sorted(lb.items())) if lb else ""))


def page(kv) -> str:
    snap = metrics.read(kv, metrics.snapshot())
    now_min = int(time.time() // 60)
    minutes = snap.get("minutes") or {}
    # (a rate ends at the last whole minute: the one under way would always look like a drop)
    charts = "".join(_chart(title, unit, _series(minutes.get(name, []), how, now_min - (how == "rate")),
                            now_min - (how == "rate"))
                     for title, name, how, unit in CHARTS if name in minutes)
    bounds = snap.get("bounds") or metrics.BOUNDS_MS
    rows = "".join(
        f"<tr><td>{_label(n, lb)}</td><td>{h[-1]:,}</td><td>{_fmt(h[-2] / h[-1] if h[-1] else 0)}</td>"
        f"<td>{_fmt(metrics.quantile(h, .5, bounds))}</td><td>{_fmt(metrics.quantile(h, .95, bounds))}</td>"
        f"<td>{_dist(h, bounds)}</td></tr>"
        for n, lb, h in snap["hists"])
    counts = "".join(f"<tr><td>{_label(n, lb)}</td><td>{_fmt(v)}</td></tr>"
                     for n, lb, v in snap["counters"] + snap["gauges"])
    procs = snap.get("processes", 0)
    return (f"<h2>The last hour</h2><div class=charts>{charts or '<p class=muted>Nothing yet.</p>'}</div>"
            f"<h2>Timings <small class=muted>since start · {procs} process{'es' if procs != 1 else ''}</small></h2>"
            "<table class=timings><tr><th></th><th>count</th><th>mean ms</th><th>p50 ≤</th><th>p95 ≤</th>"
            f"<th>ms</th></tr>{rows}</table>"
            + (f"<h2>Counts</h2><table class=timings><tr><th></th><th>value</th></tr>{counts}</table>"
               if counts else ""))
