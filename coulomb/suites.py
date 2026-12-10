"""Encryption suites: which cryptography a sealed thing uses (design C.B.1).

Everything sealed names its suite ("suite": n): sealed records, box keys,
the device keys a device publishes. The suite is fixed where it starts:
a conversation (a room, a group, a DM session, a circle, the personal box)
keeps the suite it began with, and a later suite comes in as a new
conversation, never by changing what's already sealed. So several suites
run side by side, and someone who hasn't upgraded keeps working in the
conversations they're in.

A suite here is
  * active: new conversations may use it;
  * read-only: what's sealed with it still opens, nothing new is sealed
    (a suite found weak goes here);
  * unknown: newer than this code, or retired from it. A retired suite's
    content is opened by a release that still knows it, which exports it
    (coulomb_app.archive) for this one to import.

Each device lists the suites it can seal with (`devkeys` "suites"; none
listed means [1]), and a new conversation takes the newest suite all its
members can use (`choose`).

A suite's code stays as it is once released: tests/vectors/suite<n> holds
records sealed with it that must open forever.
"""

from __future__ import annotations

from dataclasses import dataclass

ACTIVE, READ_ONLY = "active", "read-only"


@dataclass(frozen=True)
class Suite:
    n: int
    what: str
    state: str


SUITES = {
    1: Suite(1, "X-Wing (X25519 + ML-KEM-768) HPKE, HKDF-SHA256, ChaCha20-Poly1305, Ed25519; "
                "MLS-style groups (coulomb-mls/v1), PQXDH and the Double Ratchet (coulomb-ratchet/v1)", ACTIVE),
}
CURRENT = 1  # what new conversations use when everyone can
ASSUMED = (1,)  # a device that lists no suites (from before the list)


class UnsupportedSuite(ValueError):
    """Sealed with a suite this code can't use."""


def readable(n) -> bool:
    return isinstance(n, int) and not isinstance(n, bool) and n in SUITES


def sealable(n) -> bool:
    return readable(n) and SUITES[n].state == ACTIVE


def why_not(n) -> str:
    """Why this code can't seal with suite `n`."""
    if readable(n):
        return f"encryption suite {n} is read-only here"
    return _why(n)


def _why(n) -> str:
    if isinstance(n, int) and not isinstance(n, bool) and n > max(SUITES):
        return f"encryption suite {n} is newer than this version of coulomb: update to read it"
    return f"encryption suite {n!r} isn't one this version of coulomb knows (an older release can export it)"


def check_open(n):
    if not readable(n):
        raise UnsupportedSuite(_why(n))


def check_seal(n):
    check_open(n)
    if not sealable(n):
        raise UnsupportedSuite(f"encryption suite {n} is read-only here: what's sealed with it opens, "
                               "nothing new is sealed with it")


def mine() -> list[int]:
    """The suites this device can seal with, newest first (its `devkeys` list)."""
    return sorted((n for n, s in SUITES.items() if s.state == ACTIVE), reverse=True)


def listed(devkeys: dict | None) -> list[int]:
    """The suites a device's `devkeys` say it can use."""
    got = (devkeys or {}).get("suites")
    if not isinstance(got, list) or not got:
        return list(ASSUMED)
    return [n for n in got if isinstance(n, int) and not isinstance(n, bool)]


def choose(members: list[list[int]]) -> int:
    """The suite for a new conversation: the newest every member (each a
    list of the suites one of them can use) and this device can seal with."""
    common = set(mine())
    for m in members:
        common &= set(m)
    if not common:
        raise UnsupportedSuite("no encryption suite everyone here can use: someone needs to update")
    return max(common)
