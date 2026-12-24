"""Handles (design C.N): short names for an identity, each checked against it both ways.

An identity's ID is the only thing records point at; a handle is a name for it that
anyone can check:

- `alice@host`: a server's name for one of its sites. GET
  `https://host/.well-known/coulomb-handle?name=alice` answers {"id": "c1i…",
  "locations": [where its identity file is]}.
- `alice.example`: a domain of one's own. The same file at
  `https://alice.example/.well-known/coulomb-handle` (a static file will do: the
  query is ignored), naming the identity.

Either counts only if the identity's own signed authority lists the handle too
(`VerifiedAuthority.handles`; the first is the one it prefers): a server or a
domain can't claim someone who didn't claim it back, and someone can't claim a
name the server or domain doesn't give them. Moving keeps the ID: the old handle
stops checking out once either side drops it.

Looking a handle up makes the looker fetch from whatever domain a text names, so
`Checker` keeps to small answers, short waits and a few lookups a post (failures
included), remembers answers a while (failures too), and the fetch it's given is
the server's guarded one (`limited_fetch`: public addresses only, checked on the
connection). Handles are kept in ASCII (internationalized domains as `xn--`);
`shown` decides whether a reader sees the Unicode form, and `odd` flags text
that mixes scripts or reads like a name it isn't.
"""

from __future__ import annotations

import json
import re
import threading
import time
import unicodedata
import urllib.parse
from typing import ClassVar

WELL_KNOWN = "/.well-known/coulomb-handle"
HANDLES_MAX = 8  # an identity's handles
LOOKUPS_MAX = 8  # network lookups for one text (a post), failures included
ANSWER_MAX = 16 * 1024  # a handle's answer
IDENTITY_MAX = 1024 * 1024  # an identity file fetched to check one
FETCHES_MAX = 6  # requests for one lookup (its answer, then its identity and recovery events)
TIMEOUT_S = 5
OK_S = 3600  # a lookup's answer, remembered
FAIL_S = 600  # a failed one
CACHE_MAX = 4096

NAME = r"[a-z0-9](?:[a-z0-9_.-]{0,62}[a-z0-9])?"
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_TLD = re.compile(r"(?:[a-z][a-z0-9-]{0,61}[a-z0-9]|xn--[a-z0-9-]{1,59})")
_NAME = re.compile(NAME)
_PORT = re.compile(r"[0-9]{1,5}")
# How a handle is written in text (after "@"): a name, and a host (in any script) if it's a server's.
TEXT = NAME + r"(?:@(?:[\w-]{1,63}(?:\.[\w-]{1,63})+|localhost)(?::[0-9]{1,5})?)?"


# --- the grammar ---------------------------------------------------------------------------------

def host_key(host: str) -> str | None:
    """A host as kept: lowercase ASCII (`xn--` for other scripts), with its port if it has
    one; None if it isn't a usable domain (an address, one label: only `localhost`)."""
    host, _, port = host.lower().partition(":")
    if port and not _PORT.fullmatch(port):
        return None
    if host == "localhost":
        return host + (":" + port if port else "")
    labels = host.split(".")
    if len(labels) < 2 or len(host) > 253:
        return None
    out = []
    for label in labels:
        if not label.isascii():
            try:
                label = label.encode("idna").decode("ascii")
            except UnicodeError:
                return None
        if not _LABEL.fullmatch(label):
            return None
        out.append(label)
    if not _TLD.fullmatch(out[-1]):
        return None
    return ".".join(out) + (":" + port if port else "")


def key(text: str) -> str | None:
    """A handle as written (without its "@"), as kept: `name`, `name@host` or `domain`;
    None if it isn't one."""
    name, at, host = text.lower().partition("@")
    if not _NAME.fullmatch(name):
        return None
    if not at:
        return name
    h = host_key(host)
    return f"{name}@{h}" if h else None


def kind(h: str) -> str:
    """"server" (name@host), "domain" (a name with a top-level domain: also one to look up
    on the network) or "local" (a name the people one knows answer to)."""
    if "@" in h:
        return "server"
    return "domain" if "." in h and host_key(h) == h and ":" not in h else "local"


def is_claim(h) -> bool:
    """A handle an identity can list: a server's or a domain, as kept."""
    return isinstance(h, str) and key(h) == h and kind(h) != "local" and len(h) <= 300


def url_of(h: str) -> str:
    """Where a handle's answer is."""
    if "@" in h:
        name, host = h.split("@")
        return f"{_scheme(host)}://{host}{WELL_KNOWN}?name={urllib.parse.quote(name)}"
    return f"https://{h}{WELL_KNOWN}"


def _scheme(host: str) -> str:
    bare = host.partition(":")[0]
    return "http" if bare == "localhost" or bare.endswith(".localhost") else "https"


def answer(iid_text: str, locations: list[str]) -> bytes:
    """A handle's answer (what a server serves, or a domain's static file holds)."""
    return json.dumps({"id": iid_text, "locations": list(locations)}).encode()


# --- how it reads --------------------------------------------------------------------------------

_LOOKALIKE_SCRIPTS = frozenset({"CYRILLIC", "GREEK", "ARMENIAN", "CHEROKEE", "COPTIC", "FULLWIDTH"})
_JOINED = {"HIRAGANA": "HAN", "KATAKANA": "HAN", "CJK": "HAN", "HANGUL": "HAN", "BOPOMOFO": "HAN"}


def _script(c: str) -> str | None:
    """A letter's script (Han, Hiragana, Katakana and Hangul counted as one: they're written
    together); None for what any script uses (digits, punctuation, marks, spaces)."""
    if not c.isalpha():
        return None
    word = unicodedata.name(c, "?").split(" ")[0]
    return _JOINED.get(word, word)


def scripts(text: str) -> set[str]:
    return {s for s in map(_script, text) if s is not None}


# The common look-alikes of Latin letters (a few of Unicode's confusables, UTS #39): what a
# name is "read as" when telling whether it imitates another.
_SKELETON = str.maketrans({
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "і": "i", "ј": "j", "ѕ": "s",
    "һ": "h", "ԁ": "d", "ԛ": "q", "ԝ": "w", "ӏ": "l", "к": "k", "м": "m", "т": "t", "в": "b", "н": "h",
    "α": "a", "ο": "o", "ρ": "p", "ν": "v", "τ": "t", "ι": "i", "κ": "k", "χ": "x", "υ": "u", "ε": "e",
    "ı": "i", "ɡ": "g", "ɑ": "a", "ℓ": "l", "0": "o", "1": "l",
})


def skeleton(text: str) -> str:
    """What a name reads as: case and accents folded, look-alikes as the Latin they imitate."""
    t = unicodedata.normalize("NFKD", text.casefold())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return t.translate(_SKELETON).replace("rn", "m").replace("vv", "w")


def odd(text: str, known: set[str] = frozenset()) -> bool:
    """Whether text should be flagged: it mixes scripts (a Cyrillic "а" in "alice"), or reads
    as one of `known` (names already seen: handles, people's names) without being it."""
    if len(scripts(text)) > 1:
        return True
    sk = skeleton(text)
    return any(k != text and skeleton(k) == sk for k in known)


def shown(h: str, known: set[str] = frozenset()) -> tuple[str, bool]:
    """(how a kept handle reads, whether to flag it). A host in another script is shown in its
    own letters only when each label is in one script that doesn't imitate Latin, and doesn't
    read as one of `known`; otherwise as kept (`xn--`), flagged."""
    name, at, host = h.rpartition("@") if "@" in h else ("", "", h)
    if "xn--" not in host:
        return h, odd(h, known)
    labels = []
    for label in host.partition(":")[0].split("."):
        try:
            u = label.encode("ascii").decode("idna") if label.startswith("xn--") else label
        except UnicodeError:
            return h, True
        found = scripts(u)
        if len(found) > 1 or found & _LOOKALIKE_SCRIPTS:
            return h, True
        labels.append(u)
    port = host.partition(":")[2]
    text = name + at + ".".join(labels) + (":" + port if port else "")
    return (h, True) if odd(text, known) else (text, False)


# --- looking one up --------------------------------------------------------------------------------

class Budget:
    """Lookups left for one text: each one not already remembered costs one, failed or not."""

    def __init__(self, n: int = LOOKUPS_MAX):
        self.left = n

    def take(self) -> bool:
        if self.left <= 0:
            return False
        self.left -= 1
        return True


class Rate:
    """Network lookups one account may start: `per_s` a second, up to `burst` at once (a
    text's worth: LOOKUPS_MAX), so looking up stays thorough for what's written and can't be
    turned into a stream of fetches. Answers already remembered cost nothing."""

    def __init__(self, per_s: float = 1.0, burst: int = LOOKUPS_MAX, clock=time.monotonic, kind: str | None = None):
        self.per_s, self.burst, self.clock = per_s, burst, clock
        self.kind = kind  # (counted when it refuses: coulomb.metrics "limited")
        self.tokens, self.at = float(burst), clock()
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            now = self.clock()
            self.tokens = min(self.burst, self.tokens + (now - self.at) * self.per_s)
            self.at = now
            if self.tokens >= 1:
                self.tokens -= 1
                return True
        if self.kind:
            from . import metrics

            metrics.limited(self.kind)
        return False


class Checker:
    """Looks handles up (`lookup(handle) -> identity or None`), remembering answers a while.
    `fetch(url, most) -> bytes | None`: the guarded fetch (`limited_fetch`); `verify(iid,
    locations, fetch) -> VerifiedAuthority | None`: the identity, fetched and checked
    (default: `authority_from`). Shared by a server's threads."""

    def __init__(self, fetch, verify=None, clock=time.time):
        self.fetch, self.verify, self.clock = fetch, verify or authority_from, clock
        self._seen: dict[str, tuple[bytes | None, float]] = {}
        self._lock = threading.Lock()

    def remembered(self, h: str) -> tuple[bool, bytes | None]:
        with self._lock:
            got = self._seen.get(h)
        if got is None or got[1] < self.clock():
            return False, None
        return True, got[0]

    def forget(self, h: str) -> None:
        """Look it up afresh next time (its owner says they've just put its file up)."""
        with self._lock:
            self._seen.pop(h, None)

    def lookup(self, h: str, budget: Budget | None = None, rate: Rate | None = None) -> bytes | None:
        """Whom `h` names (None: no one, or not looked up: past `budget`, the text's, or `rate`,
        the account's)."""
        h = key(h) or ""
        if kind(h) == "local":
            return None
        known, iid = self.remembered(h)
        if known:
            return iid
        if budget is not None and not budget.take() or rate is not None and not rate.take():
            return None
        iid = self._check(h)
        with self._lock:
            if len(self._seen) >= CACHE_MAX:
                self._seen.pop(next(iter(self._seen)))
            self._seen[h] = (iid, self.clock() + (OK_S if iid is not None else FAIL_S))
        return iid

    def _check(self, h: str) -> bytes | None:
        got = self._found(h)
        return got[0] if got is not None else None

    def find(self, text: str):
        """Whom someone means (to follow them), as they'd write it: a handle (`name@host`,
        `@name@host`, a domain), a page of theirs on a server (`host/@name`), or their site's
        address. Their identity, verified (its locations among it), or None. Not remembered: an
        action of the user's, once."""
        t = text.strip()
        u = urllib.parse.urlsplit(t if "://" in t else "https://" + t.lstrip("@") if "/" in t else "")
        m = re.fullmatch(r"/@([^/@]+)(?:@([^/]+))?/?", u.path or "") if u.netloc else None
        if m:  # (a server's page of theirs: /@name, /@name@host)
            return self._authority(key(f"{m[1]}@{m[2] or u.netloc}") or "")
        h = key(t.lstrip("@"))
        if h and kind(h) == "server":
            return self._authority(h)
        if h and kind(h) == "domain" and "/" not in t:
            got = self._authority(h)
            if got is not None:
                return got
        base = t if "://" in t else "https://" + t
        base = base if base.endswith("/") else base + "/"
        return identity_at(base, self._fetcher())

    def _fetcher(self):
        left = [FETCHES_MAX]

        def fetch(url: str, most: int) -> bytes | None:
            if left[0] <= 0:
                return None
            left[0] -= 1
            try:
                data = self.fetch(url, most)
            except Exception:  # noqa: BLE001 -- anything a named domain does: not an answer
                return None
            return data if data is not None and len(data) <= most else None

        return fetch

    def _authority(self, h: str):
        """The identity a handle names, verified, if it names it back (None: no one)."""
        got = self._found(h)
        return got[1] if got is not None else None

    def _found(self, h: str):
        """(id, its verified authority) a handle names, if it names it back (None: no one)."""
        from .ids import parse_identity

        if not h or kind(h) == "local":
            return None
        left = [FETCHES_MAX]

        def fetch(url: str, most: int) -> bytes | None:
            if left[0] <= 0:
                return None
            left[0] -= 1
            try:
                data = self.fetch(url, most)
            except Exception:  # noqa: BLE001 -- anything a named domain does: not an answer
                return None
            return data if data is not None and len(data) <= most else None

        raw = fetch(url_of(h), ANSWER_MAX)
        try:
            got = json.loads(raw) if raw else None
            iid = parse_identity(got["id"])
            locs = [u for u in got.get("locations", []) if isinstance(u, str)][:3]
        except (ValueError, TypeError, KeyError):
            return None
        try:
            auth = self.verify(iid, locs, fetch)
        except Exception:  # noqa: BLE001 -- an identity that doesn't verify: no answer
            return None
        return (iid, auth) if auth is not None and h in auth.handles else None


def identity_at(base: str, fetch):
    """The identity whose site is at `base` (its file there, verified: it names `base` among its
    locations), or None."""
    from . import layout
    from .codec import decode
    from .identity import identity_id

    data = fetch(base + layout.IDENTITY, IDENTITY_MAX)
    try:
        iid = identity_id(decode(data)["genesis"]) if data else None
    except (ValueError, TypeError, KeyError):
        return None
    if iid is None:
        return None
    try:
        return authority_from(iid, [base], fetch)
    except Exception:  # noqa: BLE001 -- not an identity that verifies
        return None


def authority_from(iid: bytes, locations: list[str], fetch):
    """The identity `iid` as its locations serve it, verified (None if none answers)."""
    from .store import Store
    from .sync import SyncError, fetch_identity

    class F:  # (sync's fetcher shape, over the guarded fetch)
        log: ClassVar[list] = []

        def get(self, url, mutable=False):
            return fetch(url, IDENTITY_MAX)

    if not locations:
        return None
    try:
        auth, _ = fetch_identity(Store(":memory:", owner=iid), iid, locations, F(), keep_file=False)
    except SyncError:
        return None
    return auth


def limited_fetch(here=None, allow=None):
    """`fetch(url, most)` for a server's lookups: its own addresses answered in-process
    (`here(url) -> (bytes | None,)`, or None if it isn't one); others over https to public
    addresses only (`transport.public_fetch`: checked on the connection, no redirects),
    small and quick. `allow(url)`: also plain requests where a server on a private network
    or this machine may go (its own neighbours), still capped."""
    from .transport import http_request, public_fetch

    def fetch(url: str, most: int) -> bytes | None:
        if here is not None:
            got = here(url)
            if got is not None:
                return got[0]
        u = urllib.parse.urlsplit(url)
        if u.scheme == "https":
            try:
                status, _, data = public_fetch("GET", url, {"User-Agent": "coulomb/0.9"}, timeout=TIMEOUT_S,
                                               most=most)
                return data if status == 200 else None
            except Exception:  # noqa: BLE001 -- not a public address, or not answering
                if allow is None or not allow(url):
                    return None
        elif allow is None or not allow(url):
            return None
        status, data = http_request("GET", url, {"User-Agent": "coulomb/0.9"}, timeout=TIMEOUT_S, allow=allow)
        return data if status == 200 and len(data) <= most else None

    return fetch
