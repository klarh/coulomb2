"""What a device keeps: one policy per device, chosen on it (design C.X.8).

Kinds of content, each limited by age (`days`), size (`mb`), both, or
neither (None: everything). The core's:

  private_text    the private tier's items: messages, circle and room
                  history (`coulomb.items`)
  private_media   messages' and circles' images, kept here still sealed
                  (objects of kind "sealed")
  public_media    followed sites' images (objects of kind "blob")

and those the app's parts declare (`App.add`: a part's `keep_kinds()`,
registered with the store), e.g. the microblog's "public_text" (the posts
of followed sites: a time window it reads, not a size). A kind of stored
objects (`Kind.objects`) is applied here, the oldest dropped first; any
other is the part's to apply as it reads.

Images are fetched when shown and then kept; past the policy the oldest
kept are dropped from this device (not from any site), and fetched again
if shown again -- while their sites still have them. A limit on private
text is a time from which the items start (`Items.floor`): older ones are
dropped, and nothing older is taken in again -- not a backup, a transfer,
or what our other devices fill in (they're asked only for what's within
it). Our own site isn't limited here: a shallow device (C.D) holds only
what it reads of it. The policy is device state (`Store.state`, sealed),
or, on a device whose state isn't kept (the browser device's: only its
private tier is), the private tier's config (`Store.settings_in`).
"""

from __future__ import annotations

from dataclasses import dataclass

POLICY = "coulomb.keep"  # (Store.state)
DAY_MS = 86_400_000
MB = 1_000_000


@dataclass(frozen=True)
class Kind:
    name: str
    label: str
    private: bool  # (its content is the private tier's: applied with it unlocked)
    sizes: bool = True  # (limited by size too, not only by age)
    objects: str | None = None  # (stored objects of this kind: dropped here by age, then size)


CORE = (Kind("private_text", "Messages", True),
        Kind("private_media", "Images in messages and circles", True, objects="sealed"),
        Kind("public_media", "Images in posts you follow", False, objects="blob"))


def kinds(store) -> list[Kind]:
    """The core's kinds and the parts' (`Store.keep_kinds`)."""
    return [*CORE, *store.keep_kinds.values()]


def register(store, kind: Kind):
    """A part's kind (`App.add`)."""
    if any(k.name == kind.name for k in CORE) or store.keep_kinds.get(kind.name, kind) != kind:
        raise ValueError(f"another kind is called {kind.name}")
    store.keep_kinds[kind.name] = kind


def default(store) -> dict:
    return {k.name: {"days": None, "mb": None} for k in kinds(store)}


def limit(store, name: str) -> dict:
    """{"days", "mb"} of one kind (None each: no limit)."""
    return policy(store).get(name) or {"days": None, "mb": None}


def _home(store):
    """The private tier, if the device keeps its settings there (else None: `Store.state`)."""
    from .repo import Locked

    if store.settings_in is None:
        return None
    try:
        return store.settings_in()
    except Locked:
        return None


def cap(store) -> int | None:
    """The most, in MB, the device may keep of each kind limited by size (None: no ceiling): a
    hosted web account's server sets one (`store.keep_cap`: its "web.keep" limit, design C.Q.9)."""
    got = getattr(store, "keep_cap", None)
    return got() if callable(got) else got


def policy(store) -> dict:
    home = _home(store)
    got = (home.config(POLICY) if home is not None else store.state(POLICY)) or {}
    out = default(store)
    for k in out:
        if isinstance(got.get(k), dict):
            out[k].update({f: v for f, v in got[k].items() if f in ("days", "mb")})
    most = cap(store)
    if most is not None:  # (the server's ceiling: the device's own setting, as far as it goes)
        for k in kinds(store):
            if k.sizes:
                out[k.name]["mb"] = most if out[k.name]["mb"] is None else min(out[k.name]["mb"], most)
    return out


def set_policy(store, **limits) -> dict:
    """Change some kinds' limits ({"days": int or None, "mb": int or None};
    a field left out stays as it is). Returns the policy."""
    cur, known = policy(store), {k.name: k for k in kinds(store)}
    for k, lim in limits.items():
        if k not in known or not isinstance(lim, dict):
            raise ValueError(f"not a kind of content: {k}")
        if not known[k].sizes and lim.get("mb") is not None:
            raise ValueError(f"{known[k].label} is limited by days only")
        for f in ("days", "mb"):
            v = lim.get(f, cur[k][f])
            if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v <= 0):
                raise ValueError(f"{k} {f}: a whole number above 0, or none")
            cur[k][f] = v
    home = _home(store)
    if home is not None:
        home.set_config(POLICY, cur)
    elif store.settings_in is not None:
        raise ValueError("unlock this device first")
    else:
        store.set_state(POLICY, cur)
    return cur


def floor(pol: dict, items, now: int) -> int:
    """Where the private tier's items start, by age and size (0: everything)."""
    lim, at = pol["private_text"], 0
    if lim["days"]:
        at = now - lim["days"] * DAY_MS
    if lim["mb"]:
        at = max(at, items.cutoff(lim["mb"] * MB))
    return max(at, 0)


def keep_private(store, items, now: int) -> tuple[int, int]:
    """The private tier's items and its kinds of objects as the policy says.
    Returns (items, objects) dropped."""
    pol = policy(store)
    at = floor(pol, items, now)
    dropped = items.keep_from(at) if at or items.floor() else 0
    return dropped, sum(_objects(store, pol, k, now) for k in kinds(store) if k.private and k.objects)


def keep_public(store, now: int) -> int:
    """The public kinds of objects (followed sites' images, ...) as the policy says. Returns how many were dropped."""
    pol = policy(store)
    return sum(_objects(store, pol, k, now) for k in kinds(store) if not k.private and k.objects)


def usage(store, items) -> dict:
    """{kind: bytes kept here} (None: not counted here -- a part's window)."""
    out = {}
    for k in kinds(store):
        if k.name == "private_text":
            out[k.name] = items.bytes() if items is not None else 0
        else:
            out[k.name] = store.media_bytes(k.objects) if k.objects else None
    return out


def _objects(store, pol: dict, kind: Kind, now: int) -> int:
    lim = pol[kind.name]
    if not (lim["days"] or lim["mb"]):
        return 0
    return store.forget_media(kind.objects, now - lim["days"] * DAY_MS if lim["days"] else None,
                              lim["mb"] * MB if lim["mb"] else None)
