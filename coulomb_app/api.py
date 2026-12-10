"""The UI's API (`controller`): which methods it may call by name, and ids
as text at the boundary.

A method the UI calls is marked `@api(needs=...)` (and `read_only=True`
when it's safe to run while another call is writing). That mark is the
whole registry: the controller, the browser's worker and the command line
(`coulomb-app`) list what's marked, so a method can't be callable in one
place and missing from another.

`needs` says what a caller must be allowed, so a script or a bot can be
given less than everything (`NEEDS`); there's no default, so nothing is
callable without saying.

The UI passes ids as text. A parameter annotated with one of the id types
here arrives converted (`IdentityId`: "c1i…" → bytes; `ObjectId`: an
object's text form → bytes; `HexBytes`, `CircleId`, `Conversation`): None
stays None (and an optional one left blank is None), and a list of them is
converted item by item (blank items dropped). A bad id raises ValueError,
as the parsers do.
"""

from __future__ import annotations

import functools
import inspect
import types
import typing
from typing import Annotated

from coulomb.ids import parse_identity, parse_object


class Converts:
    """The metadata of an id type: how its text becomes bytes."""

    def __init__(self, fn):
        self.fn = fn


def _identity(text: str) -> bytes:
    return parse_identity(str(text).strip())


def _object(text: str) -> bytes:
    return parse_object(str(text).strip())


def _hex(text: str) -> bytes:
    return bytes.fromhex(str(text).strip())


def _circle(text: str) -> bytes:
    try:
        cid = bytes.fromhex(str(text).strip())
    except ValueError:
        cid = b""
    if len(cid) != 16:
        raise ValueError("not a circle")
    return cid


def _conversation(text: str):
    """Someone's identity (text), or a group id (kept as text)."""
    text = str(text).strip()
    return parse_identity(text) if text.startswith("c1i") else text


IdentityId = Annotated[bytes, Converts(_identity)]
ObjectId = Annotated[bytes, Converts(_object)]
HexBytes = Annotated[bytes, Converts(_hex)]
CircleId = Annotated[bytes, Converts(_circle)]
Conversation = Annotated["bytes | str", Converts(_conversation)]


def _converter(hint):
    """A function converting a value of this annotation, or None."""
    if typing.get_origin(hint) is Annotated:
        meta = next((m for m in hint.__metadata__ if isinstance(m, Converts)), None)
        if meta is not None:  # (bytes: converted already, by a caller of ours)
            return lambda v: v if v is None or isinstance(v, bytes) else meta.fn(v)
    origin = typing.get_origin(hint)
    if origin in (typing.Union, types.UnionType):
        args = typing.get_args(hint)
        for arg in args:
            got = _converter(arg)
            if got is not None:
                if type(None) in args:  # (optional: blank is none, as a form sends it)
                    return lambda v, got=got: None if v is None or (isinstance(v, str) and not v.strip()) else got(v)
                return got
    if origin is list:
        (item,) = typing.get_args(hint) or (None,)
        each = _converter(item) if item is not None else None
        if each is not None:
            return lambda v: None if v is None else [each(x) for x in v if str(x).strip()]
    return None


def _converters(fn) -> dict:
    hints = typing.get_type_hints(fn, include_extras=True)
    return {name: c for name, h in hints.items() if name != "return" and (c := _converter(h)) is not None}


NEEDS = {
    "read": "public things and this device's own state (profiles, status, devices, settings)",
    "read-private": "what only you can read: messages, circles, timelines, bookmarks, drafts, follows",
    "post": "post, edit, delete, react, repost, label, report, the profile",
    "message": "send and manage messages, groups, rooms and circles",
    "follow": "follow, unfollow, mute, choose labelers",
    "sync": "fetch what's new, publish what's pending",
    "settings": "change settings, services and site addresses",
    "devices": "approve, trust and revoke devices",
    "secret": "make or use keys, codes and credentials (recovery, backup, add-device, destinations, setup)",
}


def api(fn=None, *, needs: str, read_only: bool = False):
    """Mark a method the UI may call (see the module's docstring)."""
    if needs not in NEEDS:
        raise ValueError(f"@api needs one of {', '.join(NEEDS)}, not {needs!r}")

    def mark(f):
        state: dict = {}

        @functools.wraps(f)
        def method(self, *args, **kw):
            if "conv" not in state:
                state["conv"] = _converters(f)
                state["sig"] = inspect.signature(f)
            conv = state["conv"]
            if conv:
                bound = state["sig"].bind(self, *args, **kw)
                for name, c in conv.items():
                    if name in bound.arguments:
                        bound.arguments[name] = c(bound.arguments[name])
                return f(*bound.args, **bound.kwargs)
            return f(self, *args, **kw)

        method.api = {"read_only": read_only, "needs": needs}
        return method

    return mark(fn) if fn is not None else mark


def api_methods(cls, read_only: bool | None = None, needs: set[str] | None = None) -> set[str]:
    """Names of `cls`'s methods marked `@api` (only those `read_only`, or
    whose `needs` is among these, if given)."""
    out = set()
    for name in dir(cls):
        meta = getattr(getattr(cls, name, None), "api", None)
        if isinstance(meta, dict) and (read_only is None or meta["read_only"] == read_only) \
                and (needs is None or meta["needs"] in needs):
            out.add(name)
    return out
