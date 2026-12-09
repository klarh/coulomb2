"""What a device keeps: one policy per device, chosen on it (design C.X.8).

Four kinds of content, each limited by age (`days`), size (`mb`), both, or
neither (None: everything):

  private text    the private tier's items: messages, circle and room
                  history (`coulomb.items`)
  private media   messages' and circles' images, kept here still sealed
                  (objects of kind "sealed")
  public text     what's read of followed sites: the time window a follow
                  without one of its own reads (a selection, so the read
                  itself is limited; not by size: posts are small)
  public media    followed sites' images (objects of kind "blob")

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

KINDS = ("private_text", "private_media", "public_text", "public_media")
POLICY = "coulomb.keep"  # (Store.state)
DAY_MS = 86_400_000
MB = 1_000_000
_OBJECTS = {"private_media": "sealed", "public_media": "blob"}


def default() -> dict:
    return {k: {"days": None, "mb": None} for k in KINDS}


def _home(store):
    """The private tier, if the device keeps its settings there (else None: `Store.state`)."""
    from .repo import Locked

    if store.settings_in is None:
        return None
    try:
        return store.settings_in()
    except Locked:
        return None


def policy(store) -> dict:
    home = _home(store)
    got = (home.config(POLICY) if home is not None else store.state(POLICY)) or {}
    out = default()
    for k in KINDS:
        if isinstance(got.get(k), dict):
            out[k].update({f: v for f, v in got[k].items() if f in ("days", "mb")})
    return out


def set_policy(store, **kinds) -> dict:
    """Change some kinds' limits ({"days": int or None, "mb": int or None};
    a field left out stays as it is). Returns the policy."""
    cur = policy(store)
    for k, lim in kinds.items():
        if k not in KINDS or not isinstance(lim, dict):
            raise ValueError(f"not a kind of content: {k}")
        if k == "public_text" and lim.get("mb") is not None:
            raise ValueError("public text is limited by days only")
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
    """The private tier's items and images as the policy says. Returns (items, images) dropped."""
    pol = policy(store)
    at = floor(pol, items, now)
    dropped = items.keep_from(at) if at or items.floor() else 0
    return dropped, _media(store, pol, "private_media", now)


def usage(store, items) -> dict:
    """{kind: bytes kept here} (None: not counted -- public text, read as a window)."""
    return {"private_text": items.bytes() if items is not None else 0,
            "private_media": store.media_bytes("sealed"), "public_text": None,
            "public_media": store.media_bytes("blob")}


def public_days(store) -> int | None:
    """The window a follow without one of its own reads (None: everything)."""
    return policy(store)["public_text"]["days"]


def keep_public(store, now: int) -> int:
    """Followed sites' images as the policy says. Returns how many were dropped."""
    return _media(store, policy(store), "public_media", now)


def _media(store, pol: dict, kind: str, now: int) -> int:
    lim = pol[kind]
    if not (lim["days"] or lim["mb"]):
        return 0
    return store.forget_media(_OBJECTS[kind], now - lim["days"] * DAY_MS if lim["days"] else None,
                              lim["mb"] * MB if lim["mb"] else None)
