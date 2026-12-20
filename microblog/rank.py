"""Ordering posts by what a reader weighs (design C.RK).

A post's score is an inner product: weights in [-1, 1] times the post's percentiles, in
[0, 1], on a few axes, against a reference sample of posts (`Table`). Feeds stay cut by time;
this orders the posts within one slice (`order`). Every raw value comes from the store's
indexes: signed records held, never the post's own author's interactions.

Engagement is age-matched while a post is young and fixed at its first week's count after
that (C.RK.3): the reference keeps each sample post's count at each of `AGES`.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import time
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import UTC, datetime

from coulomb.ids import ckey, entity_of_key, owner_of, prefix_range, unckey
from coulomb.index import links_prefix, time_prefix

from .schema import ARTICLE, POST, REPOST

MINUTE, HOUR, DAY = 60_000, 3_600_000, 86_400_000
WEEK = 7 * DAY
AGES = (10 * MINUTE, HOUR, 6 * HOUR, DAY, 3 * DAY, WEEK)  # (engagement compared at these ages)
RATE_SPAN = 4 * WEEK  # (posting rate: posts in this long)
SAMPLE = 400  # reference posts: the newest this many
TABLE_TTL_S = 3600
AUTHOR_STEP = 0.1  # each further post by one author in a slice: this × Σ|w| less


@dataclass(frozen=True)
class Axis:
    name: str
    label: str
    kind: str  # "post" (fixed), "engagement" (age-matched, settles), "author", "reader", "slice"


AXES = {a.name: a for a in (
    Axis("recency", "Recency", "slice"),
    Axis("length", "Length", "post"),
    Axis("media", "Images", "post"),
    Axis("article", "Articles", "post"),
    Axis("starts", "Starts a thread", "post"),
    Axis("emphasis", "Author's emphasis", "post"),
    Axis("reactions", "Reactions", "engagement"),
    Axis("discussion", "Discussion", "engagement"),
    Axis("amplification", "Reposts and quotes", "engagement"),
    Axis("near", "Engagement near me", "engagement"),
    Axis("rate", "Posting rate", "author"),
    Axis("closeness", "Closeness", "reader"),
    Axis("affinity", "Affinity", "reader"),
)}

PRESETS = {  # (C.RK.8; "latest": no weights, date order)
    "latest": ("Latest", {}),
    "best": ("Best of", {"reactions": .8, "discussion": .6, "amplification": .4, "recency": .2}),
    "close": ("Close circle", {"closeness": .8, "near": .8, "affinity": .4, "recency": .3}),
    "long": ("Long reads", {"length": .9, "article": .5, "discussion": .3}),
    "quiet": ("Quiet voices", {"rate": -.8, "reactions": .3, "discussion": .3, "recency": .2}),
}


# A writer's site (C.RK.7): what's the same for every reader. Not recency: a period is the
# slice, and a slice-relative axis wouldn't merge across periods.
SITE_POST = ("length", "media", "article", "starts", "emphasis")
SITE_ENGAGEMENT = ("reactions", "discussion", "amplification")
SITE_AXES = SITE_POST + SITE_ENGAGEMENT
MONTH_TOP, YEAR_TOP, KEEP = 20, 30, 50  # (shown on a month's page, a year's; kept in each list)


def check_weights(weights, axes=None) -> dict[str, float]:
    """{axis: weight in [-1, 1]}, zeros left out; ValueError on anything else (`axes`: those
    allowed, else every axis)."""
    if not isinstance(weights, dict):
        raise ValueError("weights are {axis: number}")  # noqa: TRY004 -- (a form's error, shown)
    out = {}
    for k, v in weights.items():
        if k not in (AXES if axes is None else axes):
            raise ValueError(f"no such axis: {k}")
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not -1 <= v <= 1:
            raise ValueError(f"a weight is from -1 to 1 ({k})")
        if v:
            out[k] = round(float(v), 3)
    return out


def percentile(ref: list, x) -> float:
    """Mid-rank percentile of x in the sorted `ref` (0.5 when there's none)."""
    if not ref:
        return 0.5
    return (bisect_left(ref, x) + bisect_right(ref, x)) / (2 * len(ref))


def _age_at(age: int) -> int:
    """Which of AGES a post of this age is compared at: the first at or past it."""
    return next((i for i, a in enumerate(AGES) if age <= a), len(AGES) - 1)


@dataclass
class Table:
    """The reference: per axis a sorted list (engagement: one per age in AGES). `at`: when it
    was made (ms; a site's young posts are age-matched as of then)."""
    post: dict[str, list] = field(default_factory=dict)
    engagement: dict[str, list[list]] = field(default_factory=dict)
    built: float = 0.0
    size: int = 0
    at: int = 0

    def to_json(self) -> dict:
        """As a site publishes it (rank/table.json) and keeps it (config): "v" names its
        contents, so a list scored with it says which table it was."""
        body = {"ages": list(AGES), "post": self.post, "engagement": self.engagement, "size": self.size}
        v = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]
        return {"v": v, "at": self.at, **body}

    @classmethod
    def from_json(cls, d) -> Table:
        if not isinstance(d, dict):
            return cls()
        return cls(post=dict(d.get("post") or {}), engagement=dict(d.get("engagement") or {}),
                   size=int(d.get("size") or 0), at=int(d.get("at") or 0))


class Features:
    """Raw values for posts, read from one store, for one reader (`me`), at time `now` (ms).
    Caches what it reads, so one instance serves one ordering or one table."""

    def __init__(self, store, me: bytes, following, now: int | None):
        self.store, self.me, self.now = store, me, now
        self.following = set(following)
        self._near: dict[bytes, float] = {}
        self._rate: dict[bytes, int] = {}
        self._affinity: dict[bytes, int] = {}

    # --- per post ---------------------------------------------------------------------------

    def fixed(self, e) -> dict:
        rec = e.record or {}
        links = rec.get("links") or []
        hints = rec.get("hints") if isinstance(rec.get("hints"), dict) else {}
        return {"length": len(str(rec.get("text") or "").split()) + len(str(rec.get("title") or "").split()),
                "media": len(rec.get("embeds") or []),
                "article": int(e.type == ARTICLE),
                "starts": int(not any(isinstance(x, list) and x[:1] == ["reply"] for x in links)),
                "emphasis": int(hints.get("feature") is True)}

    def _times(self, rel: str, e, until: int) -> list[tuple[int, bytes]]:
        """(created, owner) of what links to post e by `rel`, made before `until`, not its author's."""
        prefix = links_prefix(rel, e.id)
        lo, hi = prefix_range(prefix)
        hi = min(hi, prefix + _uint(max(until, 0)))
        author = owner_of(e.id)
        out = []
        for k, _ in self.store.range("links", lo, hi):
            who = owner_of(entity_of_key(k))
            if who != author:
                out.append((unckey(k[len(prefix):])[0], who))
        return out

    def engagement(self, e, near: bool = True) -> dict[str, list[float]]:
        """Each engagement axis's value at each of AGES (those not reached yet: as of now; no
        `now`: what's held, which a rule can depend on). `near`: with engagement near me."""
        start = e.created or 0
        until = (start + WEEK if self.now is None else min(self.now, start + WEEK)) + 1
        got = {rel: self._times(rel, e, until) for rel in ("react", "like", "root", "repost", "quote")}
        out: dict[str, list[float]] = {a: [] for a in ("reactions", "discussion", "amplification",
                                                       *(("near",) if near else ()))}
        for age in AGES:
            cut = start + age
            reacts = [w for rel in ("react", "like") for c, w in got[rel] if c <= cut]
            thread = {w for c, w in got["root"] if c <= cut}
            amp = [w for rel in ("repost", "quote") for c, w in got[rel] if c <= cut]
            out["reactions"].append(len(reacts))
            out["discussion"].append(len(thread))
            out["amplification"].append(len(amp))
            if near:
                out["near"].append(round(sum(self.near(w) for w in (*reacts, *thread, *amp)), 3))
        return out

    # --- per account ------------------------------------------------------------------------

    def near(self, who: bytes) -> float:
        """How much an interaction by `who` counts near me: followed 1, followed by one I
        follow 0.5, else nothing (and not mine: that's affinity)."""
        if who not in self._near:
            if who == self.me:
                v = 0.0
            elif who in self.following:
                v = 1.0
            else:
                v = 0.5 if any(owner_of(entity_of_key(k)) in self.following for k, _ in
                               self.store.range("links", *prefix_range(links_prefix("follow", who)))) else 0.0
            self._near[who] = v
        return self._near[who]

    def closeness(self, who: bytes) -> int:
        return 3 if who == self.me else 2 if who in self.following else 1 if self.near(who) else 0

    def rate(self, who: bytes) -> int:
        if who not in self._rate:
            since = max(self.now - RATE_SPAN, 0)
            self._rate[who] = sum(
                self.store.count("time", time_prefix(t) + _uint(since), prefix_range(time_prefix(t))[1], owner=who)
                for t in (POST, ARTICLE, REPOST))
        return self._rate[who]

    def affinity(self, who: bytes) -> int:
        """My reactions and replies to `who`'s posts (those held)."""
        if who not in self._affinity:
            self._affinity[who] = 0 if who == self.me else sum(
                self.store.count("links", *prefix_range(links_prefix(rel, who)), owner=self.me)
                for rel in ("react", "like", "reply"))
        return self._affinity[who]

    def site_raw(self, e) -> dict:
        """What a writer's site keeps of its post (C.RK.6): the fixed values and each engagement
        value at each of AGES, all whole numbers that stop changing after the first week."""
        return {**self.fixed(e), **self.engagement(e, near=False)}

    def raw(self, e, about=None) -> dict:
        """Every raw value of a post (`about`: for a repost, the post it shares, whose values
        it takes; its own author is still the one who shared it)."""
        subject = about or e
        who = owner_of(e.id)
        return {**self.fixed(subject), "engagement": self.engagement(subject),
                "age": max(self.now - (subject.created or 0), 0),
                "rate": self.rate(who), "closeness": self.closeness(who), "affinity": self.affinity(who)}


def _uint(n: int) -> bytes:
    return ckey(int(n))


def table_from(raws, now: int, post_axes=None, engagement_axes=None) -> Table:
    """A reference from [(raw values, age)]: every one on the fixed (and other) axes, and on
    engagement only at the ages it has reached."""
    post_vals: dict[str, list] = {}
    eng_vals: dict[str, list[list]] = {}
    n = 0
    for raw, age in raws:
        for a in post_axes or ():
            post_vals.setdefault(a, []).append(raw[a])
        for a in engagement_axes or ():
            by = eng_vals.setdefault(a, [[] for _ in AGES])
            for i, v in enumerate(raw[a]):
                if age >= AGES[i]:
                    by[i].append(v)
        n += 1
    return Table(post={a: sorted(v) for a, v in post_vals.items()},
                 engagement={a: [sorted(v) for v in by] for a, by in eng_vals.items()},
                 built=time.time(), size=n, at=now)


def month_of(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m")


def month_bounds(month: str) -> tuple[int, int]:
    """[start, end) of a "YYYY-MM" month, in ms (UTC)."""
    y, m = int(month[:4]), int(month[5:7])
    start = datetime(y, m, 1, tzinfo=UTC)
    end = datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=UTC)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def site_score(raw: dict, age: int, table: Table, weights: dict[str, float]) -> int:
    """A writer's post's score, in millionths (rule outputs keep no floats). `age`: as of the
    table's day; a post newer than that has no engagement percentile yet (0.5)."""
    p = percentiles({**{a: raw[a] for a in SITE_POST}, "age": max(age, 0),
                     "engagement": {a: raw[a] for a in SITE_ENGAGEMENT}}, table)
    if age < 0:
        p.update(dict.fromkeys(SITE_ENGAGEMENT, 0.5))
    return round(sum(w * p.get(a, 0.5) for a, w in weights.items()) * 1_000_000)


def merge_top(lists, n: int) -> list:
    """The top n of several lists, each sorted best first ([score, created, ...]): exact when
    each holds its part's top n under one table and one set of weights (C.RK.6)."""
    return [list(x) for x in heapq.merge(*lists, key=lambda r: (r[0], r[1]), reverse=True)][:n]


def build_table(store, me: bytes, following, now: int | None = None) -> Table:
    """The reference: the newest SAMPLE posts and articles. Each counts on the fixed, author
    and reader axes, and on engagement only at the ages it has reached (so engagement at
    a week is from posts at least a week old)."""
    now = int(time.time() * 1000) if now is None else now
    f = Features(store, me, following, now)
    rows = []
    for t in (POST, ARTICLE):
        prefix = time_prefix(t)
        lo = prefix_range(prefix)[0]
        rows += [(k[len(prefix):], k) for k, _ in
                 store.range("time", lo, prefix + _uint(now + 1), reverse=True, limit=SAMPLE)]
    rows.sort(reverse=True)  # (by (created, owner, digest): the newest of both kinds)
    def raws():
        n = 0
        for _, k in rows:
            e = store.entity(entity_of_key(k))
            if e is None or not e.live:
                continue
            r = f.raw(e)
            yield {**r, **r["engagement"]}, r["age"]
            n += 1
            if n >= SAMPLE:
                return
    return table_from(raws(), now, ("length", "media", "article", "starts", "emphasis", "rate", "closeness",
                                    "affinity"), ("reactions", "discussion", "amplification", "near"))


def percentiles(raw: dict, table: Table) -> dict[str, float]:
    """A post's percentile on every axis but recency (that's within its slice: `order`)."""
    out = {a: percentile(table.post.get(a, []), raw[a]) for a in table.post}
    i = _age_at(raw["age"])
    for a, by_age in raw["engagement"].items():
        refs = table.engagement.get(a)
        out[a] = percentile(refs[i] if refs else [], by_age[i])
    return out


def order(items: list, weights: dict[str, float], table: Table, features: Features, store) -> list:
    """The slice's entities (ids), best first: score Σ w·p, ties newer first, and each further
    post by an author already placed losing AUTHOR_STEP × Σ|w|. No weights: as given."""
    if not weights or not items:
        return list(items)
    rows = []
    for eid in items:
        e = store.entity(eid)
        if e is None:
            continue
        about = None
        if e.type == REPOST:
            t = next((x[1] for x in (e.record or {}).get("links") or [] if x[:1] == ["repost"]), None)
            about = store.entity(t) if isinstance(t, bytes) else None
        p = percentiles(features.raw(e, about), table)
        rows.append([eid, owner_of(eid), e.created or 0, p])
    created = sorted(r[2] for r in rows)
    for r in rows:
        r[3]["recency"] = percentile(created, r[2])
        r.append(sum(w * r[3].get(a, 0.5) for a, w in weights.items()))
    step = AUTHOR_STEP * sum(abs(w) for w in weights.values())
    placed: dict[bytes, int] = {}
    out, left = [], rows
    while left:
        best = max(left, key=lambda r: (r[4] - step * placed.get(r[1], 0), r[2]))
        left = [r for r in left if r is not best]
        placed[best[1]] = placed.get(best[1], 0) + 1
        out.append(best[0])
    got = set(out)
    return out + [eid for eid in items if eid not in got]  # (any not held: after, as they came)
