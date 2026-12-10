"""What the profile's parts share (`profile`, `profile_chat`, `profile_microblog`)."""

from __future__ import annotations

import base64

from coulomb.ids import identity_text, object_text, parse_identity, parse_object


def _cursor(text: str | None) -> tuple[int, bytes] | None:
    """A page's place, from its text ("<at>.<id hex>"); None for none (or a bad one)."""
    if not text:
        return None
    at, _, h = str(text).partition(".")
    try:
        return int(at), bytes.fromhex(h)
    except ValueError:
        return None


def _cursor_of(items: list[dict]) -> str | None:
    """The place of the oldest item shown (a notice has none)."""
    x = next((x for x in items if "notice" not in x and isinstance(x.get("id"), bytes)), None)
    return f"{x['at']}.{x['id'].hex()}" if x else None


def _images(images) -> list[tuple[bytes, str]]:
    """[(bytes, alt)] from the UI's [{"data": base64, "alt"}]."""
    return [(_unb64(i.get("data")), i.get("alt") or "") for i in images or ()]


def _cid(text: str) -> bytes:
    try:
        cid = bytes.fromhex(text)
    except (TypeError, ValueError):
        cid = b""
    if len(cid) != 16:
        raise ValueError("not a circle")
    return cid


def _subject(text: str) -> bytes:
    t = text.strip()
    return parse_identity(t) if t.startswith("c1i") else parse_object(t)


def _subject_text(subject: bytes) -> str:
    from coulomb.ids import is_oid

    return object_text(subject) if is_oid(subject) else identity_text(subject)


def _unb64(data) -> bytes:
    if not isinstance(data, str):
        raise TypeError("image data must be base64 text")
    try:
        return base64.b64decode(data, validate=True)
    except ValueError:
        raise ValueError("image data isn't valid base64") from None


def _unhidden(v: dict, hidden) -> dict:
    """A view without the cards the server doesn't carry (a reply tree loses
    the branch; a page about one shows nothing). The viewer's own posts stay:
    the author is shown them, marked (web_social.Links.note)."""
    def gone(c) -> bool:
        if not isinstance(c, dict):
            return False
        for x in (c, *(y for y in c.values() if isinstance(y, dict))):
            if x.get("mine"):
                continue
            t = x.get("id")
            if isinstance(t, str) and t.startswith("c1o"):
                try:
                    if hidden(parse_object(t)):
                        return True
                except ValueError:
                    pass
        return False

    def tree(nodes):
        return [{**n, "replies": tree(n.get("replies") or [])} for n in nodes if not gone(n.get("card"))]

    out = dict(v)
    for k in ("cards", "replies", "ancestors", "more"):
        if isinstance(out.get(k), list):
            out[k] = [c for c in out[k] if not gone(c)]
    for k in ("tree", "threads"):
        if isinstance(out.get(k), list):
            out[k] = tree(out[k])
    if isinstance(out.get("notes"), list):
        out["notes"] = [n for n in out["notes"] if not any(gone(x) for x in (n, *n.values()) if isinstance(x, dict))]
    if gone(out.get("focus")):
        out.update(focus=None, ancestors=[], replies=[], tree=[], more=[])
    return out


def normalize_location(location: str) -> str:
    location = location.strip()
    if not location:
        raise ValueError("enter your site address")
    return location if location.endswith("/") else location + "/"
