"""How an item looks (design C.H): hints, schemas and the look a projection resolves.

Five layers can say how an item looks, highest first:

    reader     the person reading, in the app (never on a published page)
    curator    whoever shows the item: a `coulomb.presentation@1` record of their own
    author     `hints` on the item's record, and look keys on each of its embeds
    defaults   the author's own defaults for a projection (box settings -> engine config)
    guess      what the projection works out from the item itself

Every layer is data: text keys and small values, never CSS, HTML or code. Each
projection declares a schema (`Schema`): the keys it reads, the values each may
take, its default and how to guess it, and which values another person's item may
set on my pages (its caps). `resolve` merges the layers against a schema, dropping
unknown keys and values; pages turn the result into classes from a fixed set, so
the Content-Security-Policy needs no inline styles.

Shared vocabulary (each projection reads it its own way): `weight` (glance, note,
article), `feature` (a pin or a hero), and on the curator layer only `hidden` (true: my
pages leave the item out; "all", on an author's address: everything from them; design
C.AP.9). Namespaced keys are one projection's
(`microblog.collapse`, `gallery.span`, `gallery.stack`). On an embed, beside its
`alt`: `w`, `h` (pixels as shown), `fit` (original, square, 4:5, 16:9), `focus`
([x, y], each a whole percent 0..100 from the left and top: what a crop keeps; records
hold no floats) and `role` (cover, gallery, inline).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable

HINTS_MAX = 32  # keys in one record's hints
KEY_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}(\.[a-z][a-z0-9_-]{0,31})?")
VALUE_MAX = 64  # characters in a text value
LIST_MAX = 4

WEIGHTS = ("glance", "note", "article")
FITS = ("original", "square", "4:5", "16:9")
ROLES = ("cover", "gallery", "inline")
COLLAPSE = ("auto", "always", "never")
FOCUS = tuple(f"{x}-{y}" for y in "tcb" for x in "lcr")  # 3x3: l-t ... r-b (left/centre/right, top/centre/bottom)
EMBED_KEYS = ("w", "h", "fit", "focus", "role")
LAYERS = ("reader", "curator", "author", "defaults")


# --- what a record may carry ------------------------------------------------------------------

def _value(v):
    if isinstance(v, bool) or (isinstance(v, int) and -(1 << 31) <= v < 1 << 31):
        return v
    if isinstance(v, str) and len(v) <= VALUE_MAX and "\n" not in v:
        return v
    return None


def clean_hints(h) -> dict:
    """The usable part of a `hints` map (others' records too: what doesn't fit is dropped)."""
    out = {}
    if not isinstance(h, dict):
        return out
    for k, v in h.items():
        if len(out) >= HINTS_MAX or not isinstance(k, str) or not KEY_RE.fullmatch(k):
            continue
        if isinstance(v, list):
            vs = [x for x in (_value(x) for x in v[:LIST_MAX]) if x is not None]
            if len(vs) == len(v):
                out[k] = vs
        elif (x := _value(v)) is not None:
            out[k] = x
    return out


def check_hints(h) -> dict:
    """Hints as an author writes them: raises ValueError for what `clean_hints` would drop."""
    if h is None:
        return {}
    got = clean_hints(h)
    if not isinstance(h, dict) or got != h:
        raise ValueError(f"hints: at most {HINTS_MAX} keys (lowercase, one optional 'projection.' prefix), "
                         f"each a number, true/false, text of at most {VALUE_MAX} characters, or a list of "
                         f"up to {LIST_MAX} of these")
    return got


def snap_focus(f) -> str | None:
    """[x, y] (percent, 0..100) -> the nearest of the nine focus positions; a name passes through."""
    if isinstance(f, str):
        return f if f in FOCUS else None
    if not (isinstance(f, list) and len(f) == 2 and all(isinstance(v, int) and not isinstance(v, bool) for v in f)):
        return None
    x, y = (min(2, max(0, min(100, max(0, v)) * 3 // 101)) for v in f)
    return f"{'lcr'[x]}-{'tcb'[y]}"


def embed_look(emb) -> dict:
    """An embed's look keys as written (others' too: what doesn't fit is dropped)."""
    out = {}
    if not isinstance(emb, dict):
        return out
    for k in ("w", "h"):
        v = emb.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and 0 < v <= 1 << 16:
            out[k] = v
    if emb.get("fit") in FITS:
        out["fit"] = emb["fit"]
    if (f := snap_focus(emb.get("focus"))) is not None:
        out["focus"] = f
    if emb.get("role") in ROLES:
        out["role"] = emb["role"]
    return out


def check_embed_look(look) -> dict:
    """An embed's look keys as an author gives them (fit, focus, role): raises ValueError."""
    look = dict(look or {})
    bad = set(look) - {"fit", "focus", "role"}
    if bad:
        raise ValueError(f"an image's look takes fit, focus and role, not {', '.join(sorted(bad))}")
    if "fit" in look and look["fit"] not in FITS:
        raise ValueError(f"fit is one of {', '.join(FITS)}")
    if "role" in look and look["role"] not in ROLES:
        raise ValueError(f"role is one of {', '.join(ROLES)}")
    if "focus" in look:
        f = look["focus"]
        if isinstance(f, str) and f in FOCUS:
            return look
        if not (isinstance(f, (list, tuple)) and len(f) == 2 and all(isinstance(v, int) and not isinstance(v, bool)
                                                                     and 0 <= v <= 100 for v in f)):
            raise ValueError("focus is [x, y], each a whole percent from 0 (left, top) to 100 (right, bottom), "
                             f"or one of {', '.join(FOCUS)}")
        look["focus"] = [int(v) for v in f]
    return look


# --- schemas ------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Key:
    values: tuple | type  # the allowed values, or bool
    default: object = None
    guess: Callable | None = None  # (item) -> value or None: the projection's guess
    others: tuple | None = None  # values another person's item may set here (None: any allowed value)
    layers: tuple = LAYERS  # which layers may set it

    def ok(self, v) -> bool:
        if self.values is bool:
            return isinstance(v, bool)
        return v in self.values


@dataclass(frozen=True)
class Schema:
    """A projection's look: post keys and image keys (`resolve` and `resolve_embed`)."""
    name: str
    keys: dict = field(default_factory=dict)
    embed_keys: dict = field(default_factory=dict)

    def describe(self) -> dict:
        """What a composer shows: {key: {"values", "default"}} for posts and for images."""
        def d(ks):
            return {k: {"values": "boolean" if k_.values is bool else list(k_.values), "default": k_.default}
                    for k, k_ in ks.items()}
        return {"name": self.name, "post": d(self.keys), "image": d(self.embed_keys)}


def _merge(keys: dict, layers: list[tuple[str, dict]], item, others: bool) -> dict:
    out = {}
    for k, spec in keys.items():
        val = None
        for who, given in layers:
            if who not in spec.layers or k not in given or not spec.ok(given[k]):
                continue
            v = given[k]
            if others and who in ("author", "defaults") and spec.others is not None and v not in spec.others:
                continue  # (a cap: another person's item can't set this here)
            val = v
            break
        if val is None and spec.guess is not None:
            val = spec.guess(item)
        out[k] = spec.default if val is None or not spec.ok(val) else val
    return out


def resolve(schema: Schema, layers: list[tuple[str, dict]], item: dict, others: bool = False) -> dict:
    """An item's look in one projection. `layers`: [(who, hints)] highest first, `who` one of
    LAYERS; `item`: what the guesses read ({"type", "text", "embeds", ...}); `others`: the item
    is another person's, shown on my pages, so the schema's caps apply to its author's layers."""
    return _merge(schema.keys, layers, item, others)


def resolve_embed(schema: Schema, layers: list[tuple[str, dict]], emb: dict, others: bool = False) -> dict:
    """One image's look: the schema's image keys, plus w and h as written (never guessed)."""
    out = _merge(schema.embed_keys, layers, emb, others)
    for k in ("w", "h"):
        if k in emb:
            out[k] = emb[k]
    return out


def classes(look: dict, prefix: str = "") -> list[str]:
    """A resolved look as CSS classes from a fixed set (pages carry no inline styles)."""
    out = []
    for k, v in sorted(look.items()):
        if k in ("w", "h") or v is None or v is False:
            continue
        name = k.split(".")[-1]
        out.append(f"{prefix}{name}" if v is True else f"{prefix}{name}-{str(v).replace(':', 'x')}")
    return out


# --- the microblog's own schema ------------------------------------------------------------------

def _guess_weight(item) -> str:
    if item.get("type", "").endswith(".article@1"):
        return "article"
    text = item.get("text") or ""
    return "glance" if len(text) <= 140 and "\n\n" not in text and not item.get("embeds") else "note"


MICROBLOG = Schema("microblog", keys={
    "weight": Key(WEIGHTS, "note", _guess_weight),
    "feature": Key(bool, False, others=(False,)),  # (another person's post isn't featured on my pages)
    "microblog.collapse": Key(COLLAPSE, "auto", others=("auto", "always")),  # (nor shown whole in my feed)
}, embed_keys={
    "fit": Key(FITS, "original"),
    "focus": Key(FOCUS, "c-c"),
    "role": Key(ROLES, "gallery"),
})


# --- what a card carries ----------------------------------------------------------------------

def written_fields(rec: dict) -> dict:
    """A post's or an article's look inputs, as every card builder passes them on:
    {"kind": "post" | "article", "title", "hints", "syntax"}."""
    from .schema import ARTICLE, link_targets

    article = rec.get("type") == ARTICLE
    title = rec.get("title") if article else None
    return {"kind": "article" if article else "post",
            "title": title[:200] if isinstance(title, str) else None,
            "hints": clean_hints(rec.get("hints")),
            "syntax": sorted({f for f in link_targets(rec, "syntax") if isinstance(f, str)})}


def embed_fields(emb: dict) -> dict:
    """An embed as a card shows it: id, alt, mime, and its look keys as written."""
    return {"id": emb["id"], "alt": str(emb.get("alt") or "")[:1000], "mime": str(emb.get("mime") or ""),
            **embed_look(emb)}


def card_look(rec: dict, mine: bool, curator: dict | None = None, defaults: dict | None = None,
              reader: dict | None = None, schema: Schema = MICROBLOG) -> dict:
    """A written item's look in a projection: {"post": {...}, "embeds": [{...}]}. `curator`:
    {"hints", "embeds"} from the shower's presentation record; `defaults`: the author's (only
    passed for the shower's own items); `reader`: the person reading, in the app."""
    rec = rec if isinstance(rec, dict) else {}
    curator = curator or {}
    layers = [("reader", clean_hints(reader)), ("curator", curator.get("hints") or {}),
              ("author", clean_hints(rec.get("hints")))]
    if mine and defaults:
        layers.append(("defaults", clean_hints(defaults)))
    embs = [embed_fields(x) for x in rec.get("embeds") or [] if isinstance(x, dict) and isinstance(x.get("id"), bytes)]
    item = {"type": rec.get("type") or "", "text": rec.get("text") if isinstance(rec.get("text"), str) else "",
            "embeds": embs}
    cur = curator.get("embeds") or []
    own = image_defaults(defaults, schema) if mine else {}
    return {"post": resolve(schema, layers, item, others=not mine),
            "embeds": [resolve_embed(schema, [("curator", cur[i] if i < len(cur) else {}),
                                              ("author", {k: v for k, v in x.items() if k in EMBED_KEYS}),
                                              ("defaults", own)],
                                     x, others=not mine) for i, x in enumerate(embs)]}


def image_defaults(defaults: dict | None, schema: Schema) -> dict:
    """The author's defaults for their images in one projection: its namespaced image keys
    (`microblog.fit`, `gallery.fit`), as image keys."""
    pre = schema.name + "."
    return {k[len(pre):]: v for k, v in clean_hints(defaults).items()
            if k.startswith(pre) and k[len(pre):] in schema.embed_keys}
