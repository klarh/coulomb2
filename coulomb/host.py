"""The content host (design C.L.1, layer 3): a publication target behind
device-signed requests, serving each identity's site at once.

    https://svc.example/host/        the service (POST, like the others)
    https://svc.example/s/<name>/    a site (GET: the files, as any static host)

An identity gets a site by claiming a name with an invite the operator made
(`Host.invite`, or `coulomb-serve invite NAME`: a link, `invite_link`); with
`open_signup`, without one. The claim binds the name to the identity and to the claiming device's
key; once the site holds the identity's `coulomb/identity.cbor`, its
authority decides which devices may write, as everywhere else. A new
identity.cbor must verify against the identity and be no older than the
last one, and its signer must be an active device of the current one or of
the new one (a recovery: then the new one's recovery event must verify).

Every file verifies itself, so the host is trusted for availability only.
Files live in the key-value store (`coulomb.kv`): one namespace per site.

A site's owner can publish any file, scripts included, so sites are served
sandboxed (SITE_HEADERS): no scripts, forms or plugins run, and a page
gets an origin of its own, so it can't act as anything else on the server.
`sites_url` serves them from another address altogether.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
import re
import threading
import time
import urllib.parse
from collections.abc import Callable
from typing import ClassVar

from . import layout
from .codec import decode, encode
from .crypto import SigningKey, verify_struct
from .ids import b32, record_objects, unb32
from .kv import KV
from .services import Service, ServiceError, call, now_ms, op

NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
FILE_MAX = 72 * 1024 * 1024  # one file (a pack can be 64 MB)
SIGNUPS_HOUR = 100  # open sign-ups an hour on one server (0: no bound)
SIGNUPS_SOURCE_DAY = 3  # open sign-ups a day from one address (an IPv6 one by its /64)
REQUEST_MAX = FILE_MAX + 1024 * 1024
BATCH_BYTES = 4 * 1024 * 1024  # what the client sends per request (more, if one file is bigger)
QUOTA = 1024 * 1024 * 1024  # bytes per site, by default
CACHE_BYTES = 16 * 1024 * 1024  # bulk files kept in memory after reading them back from a bucket
CACHE_FILE_MAX = 2 * 1024 * 1024  # (bigger ones aren't kept: the most memory, the fewest read again)
INVITE_TTL_MS = 30 * 86400 * 1000
SLACK = 64 * 1024  # how far heads, the identity and the catalog may take a full site past its limit


class ReadCache:
    """The bucket's files read most recently, up to `limit` bytes in all (none bigger than
    `file_max`): the least recently read go first. Shared by the server's threads."""

    def __init__(self, limit: int = CACHE_BYTES, file_max: int = CACHE_FILE_MAX):
        import collections

        self.limit, self.file_max = limit, min(file_max, limit)
        self._files: collections.OrderedDict[tuple[str, str], bytes] = collections.OrderedDict()
        self.bytes = 0
        self.gen = 0  # (counts drops: a read begun before one doesn't put back what it dropped)
        self._lock = threading.Lock()

    def get(self, key: tuple[str, str]) -> bytes | None:
        with self._lock:
            got = self._files.get(key)
            if got is not None:
                self._files.move_to_end(key)
        return got

    def put(self, key: tuple[str, str], data: bytes, gen: int | None = None) -> None:
        if len(data) > self.file_max:
            return
        with self._lock:
            if gen is not None and gen != self.gen:
                return
            old = self._files.pop(key, None)
            self.bytes += len(data) - (len(old) if old is not None else 0)
            self._files[key] = data
            while self.bytes > self.limit:
                self.bytes -= len(self._files.popitem(last=False)[1])

    def drop(self, key: tuple[str, str]) -> None:
        with self._lock:
            self.gen += 1
            old = self._files.pop(key, None)
            if old is not None:
                self.bytes -= len(old)

    def __len__(self) -> int:
        return len(self._files)


def valid_path(p) -> bool:
    return (isinstance(p, str) and 0 < len(p) <= 400 and not p.startswith("/") and "\\" not in p
            and not any(seg in ("", ".", "..") for seg in p.split("/")) and p.isprintable())


# (a page's own <meta> CSP can only narrow this, never lift it)
NOINDEX = {"X-Robots-Tag": "noindex, nofollow"}
SITE_HEADERS = {
    "Content-Security-Policy": "sandbox; default-src 'none'; img-src 'self' data:; style-src 'self'; "
                               "media-src 'self'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
}


def _h(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()[:32]


# --- invites ----------------------------------------------------------------------------------
#
# An invite is a link to the server's web front end, which signs up from it
# in a browser; pasted into the app, it reads the rest from the server's
# /.well-known/coulomb.json:
#
#     https://box.example/app/join/<code>?name=alice#<key>
#
# `name` when the operator chose the site's name; after the #, which
# browsers never send, the start of the server's key: the app checks what
# the server says against it.

JOIN = "app/join/"
WELL_KNOWN = ".well-known/coulomb.json"
KEY_CHARS = 16  # (80 bits of the key's base32)


def invite_link(public_url: str, key: bytes, code: bytes, name: str | None = None) -> str:
    q = "?" + urllib.parse.urlencode({"name": name}) if name else ""
    return f"{public_url}{JOIN}{b32(code)}{q}#{b32(key)[:KEY_CHARS]}"


def parse_invite(text: str) -> dict:
    """{"server": its public address, "code", "name" (or None), "key": the
    start of its key (or None)} from an invite link."""
    u = urllib.parse.urlsplit(text.strip())
    head, sep, code = u.path.rpartition("/" + JOIN.rstrip("/") + "/")
    if u.scheme not in ("https", "http") or not u.netloc or not sep:
        raise ValueError("that isn't an invite link")
    try:
        raw = unb32(code.strip("/"))
    except ValueError:
        raise ValueError("that invite link is cut short (copy all of it)") from None
    name = urllib.parse.parse_qs(u.query).get("name", [None])[0]
    return {"server": f"{u.scheme}://{u.netloc}{head}/", "code": raw, "name": name,
            "key": u.fragment or None}


def resolve_invite(inv: dict, fetcher) -> dict:
    """What joining needs, from the server's /.well-known/coulomb.json:
    {"url": its host service, "key", "code", "name", "roles": {kind: url}
    (inbox, prekeys, sequencer, push), "sites": where sites are}."""
    import json

    from .transport import FetchError

    where = inv["server"] + WELL_KNOWN
    try:
        data = fetcher.get(where, mutable=True)
        info = json.loads(data) if data is not None else None
    except FetchError as e:
        raise ValueError(f"couldn't reach the server ({e})") from None
    except ValueError:
        info = None
    roles = info.get("roles") if isinstance(info, dict) else None
    if not isinstance(roles, dict) or not isinstance(roles.get("host"), str):
        raise ValueError("that server doesn't take sign-ups (it has no content host)")  # noqa: TRY004 -- what a server said
    try:
        key = unb32(info["key"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("that server's description is damaged") from None
    if inv.get("key") and not b32(key).startswith(inv["key"]):
        raise ValueError("that server isn't the one the link is for (its key doesn't match)")
    sites = info.get("sites")
    sites = sites[:-len("{name}/")] if isinstance(sites, str) and sites.endswith("/{name}/") else inv["server"] + "s/"
    return {"url": roles["host"], "key": key, "code": inv["code"], "name": inv.get("name"), "sites": sites,
            "roles": {k: u for k, u in roles.items() if k in ("inbox", "prekeys", "sequencer", "push")
                      and isinstance(u, str)}}


# --- the service ------------------------------------------------------------------------------

def _object_type(path: str, data: bytes) -> str | None:
    """An image's own type (browsers load images straight from the bucket); else the path's."""
    if path.startswith(layout.ROOT + "o/"):
        from .media import sniff

        return sniff(data)
    return None


class SiteFiles:
    """A host's sites' files read from its store and bucket directly, without a running
    host (a backup, `export-archives`): by identity (`of`), or every one of a site (`bulk`)."""

    def __init__(self, kv: KV, bucket=None):
        self.kv, self.bucket = kv, bucket

    def name_of(self, iid: bytes) -> str | None:
        """The name the identity's site was made with (its files' namespace), or None."""
        got = self.kv.get(Host.NS, "iid/" + iid.hex())
        if got is None:
            return None
        alias = self.kv.get(Host.NS, "alias/" + got.decode())
        return alias.decode() if alias is not None else got.decode()

    def get(self, name: str, path: str) -> bytes | None:
        if self.bucket is None or layout.is_mutable(path):
            return self.kv.get("site/" + name, path)
        if self.kv.get("size/" + name, path) is None:
            return None
        held = self.kv.get("held/" + name, path)
        return held if held is not None else self.bucket.under(name + "/").get(path)

    def has(self, name: str, path: str) -> bool:
        if self.bucket is None or layout.is_mutable(path):
            return self.kv.get("site/" + name, path) is not None
        return self.kv.get("size/" + name, path) is not None

    def in_bucket(self) -> bool:
        """Whether some site's files are in a bucket (the store keeps only their sizes)."""
        return any(self.kv.scan("size/" + n, "", None, 1) for n in self.names())

    def of(self, iid: bytes, path: str) -> bytes | None:
        name = self.name_of(iid)
        return None if name is None or not valid_path(path) else self.get(name, path)

    def names(self) -> list[str]:
        return [k[5:] for k, _ in self.kv.scan(Host.NS, "site/")]

    def bulk(self, name: str) -> list[str]:
        """The paths of a site only in the bucket (none without one), a page of the store at a time."""
        if self.bucket is None:
            return []
        out, after = [], None
        while True:
            got = self.kv.scan("size/" + name, "", after, 1000)
            out += [k for k, _ in got]
            if len(got) < 1000:
                return out
            after = got[-1][0]


class Host(Service):
    """Keys in the "host" namespace: "inv/<hash>" an unused invite, "used/<ref>"
    one used (and by whom: `used_invites`),
    "site/<name>" {"iid", "claim": {"wid", "key"}, "seen": [gen, rev],
    "bytes"}, "iid/<hex>" the identity's site name. A site's files are in
    the namespace "site/<name>", by path. A renamed site keeps its files
    under the name it was made with: "alias/<new>" names it, "name/<made
    with>" is what it's called now, and every name it had still serves it."""

    kind = "host"
    max_request = REQUEST_MAX
    NS = "host"

    def __init__(self, key: SigningKey, kv: KV | None = None, clock: Callable[[], int] = now_ms, net=None,
                 base_url: str = "http://localhost:8080/", fetcher=None, quota: int = QUOTA,
                 open_signup: bool = False, sites_url: str | None = None, bucket=None, cdn=None,
                 copy: str | os.PathLike | None = None, cache_bytes: int = CACHE_BYTES,
                 signups_hour: int = SIGNUPS_HOUR, signups_source_day: int = SIGNUPS_SOURCE_DAY,
                 budget: int | None = None):
        super().__init__(key, kv, clock, net)
        # Open sign-up (no invite), bounded (design C.Q.9): so many an hour on this server, so many a
        # day from one address (`take_signup`; 0: no bound), and none once the sites here keep
        # `budget` bytes together (None: no budget). Invites always work.
        self.signups_hour, self.signups_source_day, self.budget = signups_hour, signups_source_day, budget
        self._total: tuple[int, int] | None = None  # ((when, bytes): every site's, counted a minute ago at most)
        # A folder that gets a copy of every site as plain files (`<folder>/<name>/`), kept up to
        # date as they're written: to look at them as a static host would serve them. None: none.
        self.copy = SitesCopy(copy) if copy is not None else None
        # A purging CDN in front (`coulomb.cdn.Purges`): what's served stays at the edge until
        # it changes, and the host purges what each write batch and each moderation decision
        # changed. None: today's short lifetimes.
        self.cdn = cdn
        if bucket is not None and cdn is not None:
            bucket.edge = True
        # Object storage for the sites (an S3Target: S3, R2, B2, MinIO...), served from its own
        # address (sites_url: the bucket's, or a CDN's in front of it). Heads and identity files
        # stay in the store too (compare-and-swap, the authority); everything else is only in the
        # bucket, the store keeping its size (the quota). None: every file in the store.
        self.bucket = bucket
        self._recent = ReadCache(cache_bytes)  # (bulk files read back from the bucket)
        if bucket is not None:
            from . import metrics

            metrics.gauge("bucket.cache.bytes", lambda: self._recent.bytes)
        self.base_url = base_url if base_url.endswith("/") else base_url + "/"
        self.sites_url = (sites_url.rstrip("/") + "/") if sites_url else self.base_url + "s/"
        self.quota, self.open_signup = quota, open_signup
        self.fetcher = fetcher  # (for other locations of an identity's recovery events)
        # (name, iid) -> (identity.cbor bytes, store, VerifiedAuthority), per thread: each store is a SQLite
        # connection, which belongs to the thread that opened it (a server answers on many)
        self._tls = threading.local()
        self.mod = None  # this server's moderation (coulomb.moderation): what isn't served; see `moderate`
        # (in the same process: told the name of a site whose heads changed, as readers see it)
        self.on_change: list[Callable[[str], None]] = []

    def _changed(self, name: str):
        for f in list(self.on_change):
            try:
                f(name)
            except Exception:  # noqa: BLE001,S110 -- a listener's trouble isn't the writer's
                pass

    @property
    def _auth(self) -> dict[tuple, tuple]:
        got = getattr(self._tls, "auth", None)
        if got is None:
            got = self._tls.auth = {}
        return got

    def site_url(self, name: str) -> str:
        return f"{self.sites_url}{name}/"

    def _purge(self, name: str, paths) -> None:
        """Tell the CDN these paths of a site changed. Not heads (kept at the edge a few
        seconds only) nor new content-addressed files (never cached before)."""
        if self.cdn is None:
            return
        base, urls = self.site_url(name), []
        for path in paths:
            if layout.is_mutable(path):
                continue
            urls.append(base + path)
            if path == "index.html" or path.endswith("/index.html"):
                urls.append(base + path[:-len("index.html")])
        if urls:
            self.cdn.urls(urls)

    def _purge_site(self, name: str) -> None:
        if self.cdn is not None:
            self.cdn.prefix(self.site_url(name))

    @property
    def separate(self) -> bool:
        """Sites are served from their own address, not under /s/."""
        return self.sites_url != self.base_url + "s/"

    # -- operator side (the CLI calls these directly on the store) --

    def invite(self, name: str | None = None, ttl_ms: int = INVITE_TTL_MS, by: bytes | None = None,
               note: str | None = None, groups: list[str] | tuple = ()) -> bytes:
        """A one-time invite code (for `name`, or any free name). `by`: the
        identity that made it (None: the operator); `note`: who it's for;
        `groups`: the limits groups (coulomb.limits) the account it makes joins."""
        if name is not None and not NAME.match(name):
            raise ValueError("a site name is 1-32 of a-z, 0-9 and -")
        if name is not None and self.taken(name):
            raise ValueError(f"{name} is taken")
        code, at = os.urandom(16), self.clock()
        inv = {"name": name, "at": at, "until": at + ttl_ms}
        if by is not None:
            inv["by"] = by
        if note:
            inv["note"] = note
        if groups:
            inv["groups"] = list(groups)
        self.kv.putc(self.NS, "inv/" + _h(code), inv, ttl_ms)
        return code

    # --- open sign-up, bounded (design C.Q.9) -------------------------------------------------

    def total_bytes(self) -> int:
        """What every site here keeps, together (counted again a minute after the last time)."""
        now = self.clock()
        if self._total is None or now - self._total[0] > 60_000:
            self._total = (now, sum(v.get("bytes", 0) for _, v in self.kv.scanc(self.NS, "site/")))
        return self._total[1]

    def signup_closed(self) -> str | None:
        """Why open sign-up is closed now (None: it isn't): turned off, or the server's budget used."""
        if not self.open_signup:
            return "This server needs an invite to sign up: ask whoever runs it."
        if self.budget is not None and self.total_bytes() >= self.budget:
            return "This server is full for now: sign-up needs an invite."
        return None

    def _count(self, key: str, most: int, ttl_ms: int, back: bool = False) -> bool:
        """Add one to a counter, unless it's at `most` already (compared and swapped); `back`:
        take one off instead."""
        while True:
            raw = self.kv.get(self.NS, key)
            n = int(raw) if raw is not None else 0
            if back:
                if raw is None or self.kv.cas(self.NS, key, str(max(0, n - 1)).encode(), raw):
                    return True
                continue
            if n >= most:
                return False
            if (self.kv.add(self.NS, key, b"1", ttl_ms) if raw is None
                    else self.kv.cas(self.NS, key, str(n + 1).encode(), raw)):
                return True

    def take_signup(self, source: str | None = None) -> None:
        """Count one open sign-up (no invite), from `source` (a keyed hash of where it came from:
        `Moderation.source_of`), or refuse it (ServiceError): closed, too many this hour, or too
        many from there today."""
        why = self.signup_closed()
        if why:
            raise ServiceError(why)
        t = time.gmtime(self.clock() / 1000)
        mine = f"signups/src/{source}/{t.tm_yday}" if source and self.signups_source_day else None
        if mine and not self._count(mine, self.signups_source_day, 2 * 86_400_000):
            raise ServiceError("Too many sign-ups from here today: try again tomorrow, or ask for an invite.")
        if self.signups_hour and not self._count(f"signups/hour/{t.tm_yday}.{t.tm_hour}", self.signups_hour,
                                                 7_200_000):
            if mine:  # (refused: not counted against where it came from)
                self._count(mine, 0, 0, back=True)
            raise ServiceError("Too many sign-ups this hour: try again later, or ask for an invite.")

    def born(self, iid: bytes) -> int | None:
        """When this identity's site was made here (None: not here, or made before that was kept)."""
        got = self._site_of(iid)
        return got[1].get("made") if got else None

    def invites(self) -> list[dict]:
        """The unused invites, newest first: [{"ref": a short reference (not the
        code), "name", "at", "until", "by", "note"}] (what's known of each)."""
        out = [{"ref": k[4:20], **v} for k, v in self.kv.scanc(self.NS, "inv/")]
        return sorted(out, key=lambda i: i.get("at") or 0, reverse=True)

    def used_invites(self, n: int = 200) -> list[dict]:
        """The invites used, most recently first (the last `n`): [{"ref", "name" (what it was
        for, or None), "at", "until", "by", "note", "used" (when), "site" (the site it made,
        as it's called now), "iid"}]."""
        out = [{"ref": k[5:], **v, "site": self.public_name(v["site"])} for k, v in self.kv.scanc(self.NS, "used/")]
        return sorted(out, key=lambda i: i.get("used") or 0, reverse=True)[:n]

    def revoke_invite(self, ref: str) -> dict | None:
        """Take back an unused invite by its `ref` (as `invites` gives it): its
        link stops working. The invite as it was; None if there's no such one."""
        if not (isinstance(ref, str) and len(ref) == 16 and all(c in "0123456789abcdef" for c in ref)):
            return None
        got = self.kv.scanc(self.NS, "inv/" + ref)
        if len(got) != 1 or not self.kv.delete(self.NS, got[0][0]):
            return None
        return {"ref": ref, **got[0][1]}

    def pending(self, code: bytes) -> dict | None:
        """An unused invite: {"name": the site's name, or None}; None if
        there's no such invite (used, expired)."""
        return self.kv.getc(self.NS, "inv/" + _h(code)) if isinstance(code, bytes) else None

    def sites(self) -> list[dict]:
        """[{"name": what it's called now, "store": the name it was made with, "iid", "bytes", "published"}]"""
        out = []
        for k, s in self.kv.scanc(self.NS, "site/"):
            store = k[5:]
            out.append({"name": self.public_name(store), "store": store, "iid": s["iid"], "bytes": s.get("bytes", 0),
                        "published": self.kv.get("site/" + store, layout.IDENTITY) is not None})
        return out

    def copy_all(self):
        """Fill the copy folder with every site's files as they are now (at startup: what was
        written before it was turned on, or while the server was stopped)."""
        if self.copy is None:
            return
        for k, _ in list(self.kv.scan(self.NS, "site/")):
            name = k[5:]
            paths = [p for p, _ in self.kv.scan("site/" + name)] + [p for p, _ in self.kv.scan("size/" + name)]
            self.copy.fill(name, paths, lambda p, name=name: self._file(name, p))

    def resolve(self, name: str) -> str:
        """The name a site was made with (its files' namespace), from any name it has had."""
        got = self.kv.get(self.NS, "alias/" + name)
        return got.decode() if got is not None else name

    def public_name(self, store: str) -> str:
        got = self.kv.get(self.NS, "name/" + store)
        return got.decode() if got is not None else store

    def handle_answer(self, name: str) -> bytes | None:
        """What GET /.well-known/coulomb-handle?name= answers for a site here (`coulomb.handles`):
        its identity and where its identity file is. None: no such site, not published yet, or
        withheld. The handle counts only if that identity lists it too."""
        from .handles import answer
        from .ids import identity_text

        if not (isinstance(name, str) and NAME.match(name)):
            return None
        store = self.resolve(name)
        site = self.kv.getc(self.NS, "site/" + store)
        if site is None or self.kv.get("site/" + store, layout.IDENTITY) is None \
                or self.withheld(store, layout.IDENTITY):
            return None
        return answer(identity_text(site["iid"]), [self.site_url(self.public_name(store))])

    def handle_host(self) -> str | None:
        """The host this server's handles are at (`alice@<it>`): its public address's, if
        that's a name (not an address)."""
        from .handles import host_key

        return host_key(urllib.parse.urlsplit(self.base_url).netloc)

    def taken(self, name: str) -> bool:
        return self.kv.get(self.NS, "site/" + name) is not None or self.kv.get(self.NS, "alias/" + name) is not None

    def rename(self, name: str, new: str) -> str:
        """Call a site `new` from now on (its old names still serve it). Returns its new address."""
        if not NAME.match(new):
            raise ValueError("a site name is 1-32 of a-z, 0-9 and -")
        if self.separate:
            raise ValueError("sites served from their own address can't be renamed here")
        store = self.resolve(name)
        if self.kv.getc(self.NS, "site/" + store) is None:
            raise ValueError(f"no site {name}")
        if self.resolve(new) != store and self.taken(new):
            raise ValueError(f"{new} is taken")
        if new != store:
            self.kv.put(self.NS, "alias/" + new, store.encode())
            self.kv.put(self.NS, "name/" + store, new.encode())
        else:
            self.kv.delete(self.NS, "name/" + store)
        return self.site_url(new)

    def drop(self, name: str) -> bool:
        """Delete a site and its files (its names are free again)."""
        name = self.resolve(name)
        s = self.kv.getc(self.NS, "site/" + name)
        if s is None:
            return False
        for k, v in list(self.kv.scan(self.NS, "alias/")):
            if v.decode() == name:
                self.kv.delete(self.NS, k)
        self.kv.delete(self.NS, "name/" + name)
        for k, _ in self.kv.scan("site/" + name):
            self.kv.delete("site/" + name, k)
            if self.bucket is not None:
                self.bucket.under(name + "/").delete(k)
                self._folder_redirect(name, k, False)
        for k, _ in self.kv.scan("size/" + name):
            self.kv.delete("size/" + name, k)
            self.bucket.under(name + "/").delete(k)
            self._folder_redirect(name, k, False)
        for k, _ in self.kv.scan("held/" + name):
            self.kv.delete("held/" + name, k)
        for k, _ in self.kv.scan("standfor/" + name):
            self.kv.delete("standfor/" + name, k)
        for k, _ in self.kv.scan("standin/" + name):
            self.kv.delete("standin/" + name, k)
            if self.bucket is not None:
                self.bucket.under(name + "/").delete(k)
        self.kv.delete(self.NS, "iid/" + s["iid"].hex())
        self.kv.delete(self.NS, "site/" + name)
        if self.copy is not None:
            self.copy.drop(name)
        self._auth.pop((name, s["iid"]), None)  # (this thread's; others' are keyed by the identity too)
        self._purge_site(name)
        return True

    # -- device side --

    @op
    def claim(self, req):
        """{"device": the signing device's key, "code" (an invite), "name"
        (the one asked for; else the invite's)} -> {"location"}. An invite's
        name is a suggestion: whoever takes it may choose another free one.
        Claiming again, by the same identity, is fine."""
        a, iid, wid = req["args"], req.get("iid"), req.get("wid")
        dev = a.get("device")
        if not (isinstance(iid, bytes) and isinstance(wid, bytes) and isinstance(dev, bytes)):
            raise ServiceError("bad claim")
        if not verify_struct(dev, "service-request", req):
            raise ServiceError("bad request signature")
        self._fresh(req)
        mine = self.kv.get(self.NS, "iid/" + iid.hex())
        if mine is not None:
            name = mine.decode()
            s = self.kv.getc(self.NS, "site/" + name)
            if self.kv.get("site/" + name, layout.IDENTITY) is None:  # nothing published yet: this device now
                self.kv.putc(self.NS, "site/" + name, {**s, "claim": {"wid": wid, "key": dev}})
            return {"location": self.site_url(self.public_name(name)), "name": self.public_name(name)}
        code = a.get("code")
        inv = self.kv.getc(self.NS, "inv/" + _h(code)) if isinstance(code, bytes) else None
        if inv is None and not self.open_signup:
            raise ServiceError("this invite isn't valid (used, expired, or for another host)")
        if inv is None:
            self.take_signup()  # (open: counted, and refused when closed for now)
        name = a.get("name") or (inv or {}).get("name")
        if not (isinstance(name, str) and NAME.match(name)):
            raise ServiceError("a site name is 1-32 of a-z, 0-9 and -")
        if inv is not None and not self.kv.delete(self.NS, "inv/" + _h(code)):
            raise ServiceError("this invite was just used")
        site = {"iid": iid, "claim": {"wid": wid, "key": dev}, "seen": None, "bytes": 0, "files": 0,
                "made": self.clock()}
        if self.kv.get(self.NS, "alias/" + name) is not None or not self.kv.addc(self.NS, "site/" + name, site):
            if inv is not None:
                left = inv["until"] - self.clock() if "until" in inv else INVITE_TTL_MS
                self.kv.putc(self.NS, "inv/" + _h(code), inv, max(left, 1))  # (not spent)
            raise ServiceError(f"the name {name} is taken")
        self.kv.put(self.NS, "iid/" + iid.hex(), name.encode())
        if inv is not None:  # (whose invite became which site: Moderation → Invites)
            self.kv.putc(self.NS, "used/" + _h(code)[:16], {**inv, "used": self.clock(), "site": name, "iid": iid})
            for gid in inv.get("groups") or ():  # (an invite with more room: its groups)
                if self.mod is not None:
                    try:
                        self.mod.limits.add(None, gid, iid, reason=f"invite {_h(code)[:16]}")
                    except ValueError:
                        pass  # (a group deleted since: the account is made anyway)
        return {"location": self.site_url(name), "name": name}

    def _authority(self, name: str, site: dict):
        """The identity as its site holds it (verified when it was written;
        re-read when another process wrote a newer one)."""
        data = self.kv.get("site/" + name, layout.IDENTITY)
        if data is None:
            return None
        cached = self._auth.get((name, site["iid"]))
        if cached and cached[0] == data:
            return cached[1]
        return self._verified(name, site, data)[1]

    def _verified(self, name: str, site: dict, data: bytes):
        """(a store holding the identity file `data` verified, its authority). The store isn't
        kept (an SQLite database in memory for each open account and thread: about half a MB):
        only the authority is, until the file changes."""
        from .store import Store
        from .sync import SyncError, fetch_identity

        store = Store(":memory:", owner=site["iid"])
        try:
            auth, _ = fetch_identity(store, site["iid"], [self.site_url(name)], self._fetcher(name, data),
                                     keep_file=False)
        except SyncError as e:
            raise ServiceError(f"the site's identity doesn't verify: {e}") from None
        self._auth[(name, site["iid"])] = (data, auth)
        return store, auth

    def _fetcher(self, name: str, own: bytes):
        host = self

        class F:  # this site from the store; other locations over the network
            log: ClassVar[list] = []

            def get(self, url, mutable=False):
                if url == host.site_url(name) + layout.IDENTITY:
                    return own
                if host.fetcher is None:
                    return None
                return host.fetcher.get(url, mutable)

        return F()

    def _writer(self, req, new_identity: bytes | None = None) -> tuple[str, dict]:
        """(name, site) of the identity whose device signed `req`."""
        iid, wid = req.get("iid"), req.get("wid")
        mine = self.kv.get(self.NS, "iid/" + iid.hex()) if isinstance(iid, bytes) else None
        if mine is None:
            raise ServiceError("no site here for this identity (claim one with an invite)")
        name = mine.decode()
        site = self.kv.getc(self.NS, "site/" + name)
        auth = self._authority(name, site)
        keys = []
        if auth is None:
            if site.get("claim") and site["claim"]["wid"] == wid:
                keys.append(site["claim"]["key"])
        else:
            keys.append(_active(auth).get(wid))
        if new_identity is not None:
            keys.append(_active(self._check_identity(name, site, new_identity)).get(wid))
        if not any(k and verify_struct(k, "service-request", req) for k in keys):
            raise ServiceError("not signed by an active device of this identity")
        self._fresh(req)
        return name, site

    def _check_identity(self, name: str, site: dict, data: bytes):
        """A new identity.cbor: it verifies, and isn't older than the last."""
        from .identity import IdentityError, verify_identity
        from .store import Store
        from .sync import served_by

        held = self.kv.get("site/" + name, layout.IDENTITY)
        store = self._verified(name, site, held)[0] if held is not None else Store(":memory:", owner=site["iid"])
        seen = store.last_seen(site["iid"])
        try:
            return verify_identity(data, site["iid"], seen,
                                   served=served_by(data, self.site_url(name), seen, self._fetcher(name, data)))
        except (IdentityError, ValueError) as e:
            raise ServiceError(f"that identity doesn't verify: {e}") from None

    def _bulk(self, path: str) -> bool:
        """Only in the bucket (with one): not a head or an identity file."""
        return self.bucket is not None and not layout.is_mutable(path)

    def has_file(self, name: str, path: str) -> bool:
        """Whether the site (by the name it was made with) has the file, without reading it."""
        if not self._bulk(path):
            return self.kv.get("site/" + name, path) is not None
        return self.kv.get("size/" + name, path) is not None

    def _file(self, name: str, path: str) -> bytes | None:
        """A site's file, from the store or the bucket."""
        if not self._bulk(path):
            return self.kv.get("site/" + name, path)
        if self.kv.get("size/" + name, path) is None:
            return None
        held = self.kv.get("held/" + name, path)
        if held is not None:
            return held
        from . import metrics

        hit = self._recent.get((name, path))
        metrics.count("bucket.cache", result="miss" if hit is None else "hit")
        if hit is None:
            gen = self._recent.gen
            hit = self.bucket.under(name + "/").get(path)
            if hit is not None:
                self._recent.put((name, path), hit, gen)
        return hit

    def _write(self, name: str, site: dict, path: str, data: bytes | None, expect=False) -> bool:
        ns = "site/" + name
        if self._bulk(path):  # (never compared-and-swapped: heads aren't bulk)
            raw = self.kv.get("size/" + name, path)
            old_n = int(raw) if raw is not None else 0
            delta = (0 if data is None else len(data)) - old_n
            site["_fdelta"] = site.get("_fdelta", 0) + (data is not None) - (raw is not None)
            self._recent.drop((name, path))
            if data is None or self._verdict(name, site, path, data) is not None:
                self.bucket.under(name + "/").delete(path)  # (withheld: kept here, out of the bucket)
                if data is None:
                    self.kv.delete("size/" + name, path)
                    self.kv.delete("held/" + name, path)
                    self._stand_out(name, path)
                else:
                    self.kv.put("held/" + name, path, data)
                    self.kv.put("size/" + name, path, str(len(data)).encode())
                self._folder_redirect(name, path, False)
            else:
                self.bucket.under(name + "/").put(path, data, _object_type(path, data))
                self.kv.put("size/" + name, path, str(len(data)).encode())
                self.kv.delete("held/" + name, path)
                self._stand_out(name, path)
                self._folder_redirect(name, path, True)
            site["bytes"] = max(0, site.get("bytes", 0) + delta)
            site["_delta"] = site.get("_delta", 0) + delta
            if self.copy is not None:
                self.copy.write(name, path, data)
            return True
        old = self.kv.get(ns, path)
        delta = (0 if data is None else len(data)) - (0 if old is None else len(old))
        if expect is not False:
            if not self.kv.cas(ns, path, data, expect):
                return False
        elif data is None:
            self.kv.delete(ns, path)
        else:
            self.kv.put(ns, path, data)
        if self.bucket is not None:  # (a copy where readers read; the store stays the authority)
            try:
                b = self.bucket.under(name + "/")
                there = data is not None and self._verdict(name, site, path, data) is None
                b.put(path, self._public(name, path, data)) if there else b.delete(path)
                self._folder_redirect(name, path, there)
            except Exception:
                if expect is not False:  # (the swap didn't reach readers: undone, so the device tries again)
                    self.kv.cas(ns, path, old, data)
                elif old is None:
                    self.kv.delete(ns, path)
                else:
                    self.kv.put(ns, path, old)
                raise
        site["bytes"] = max(0, site.get("bytes", 0) + delta)
        site["_delta"] = site.get("_delta", 0) + delta
        site["_fdelta"] = site.get("_fdelta", 0) + (data is not None) - (old is not None)
        if self.copy is not None:
            self.copy.write(name, path, data)
        return True

    def _folder_redirect(self, name: str, path: str, there: bool):
        """In object storage (no index pages): beside a folder's index.html, the folder's address
        without its slash ("blog/post", the site's own "name"), a page sending it on to "post/"."""
        if not getattr(self.bucket, "flat", False) or not (path == "index.html" or path.endswith("/index.html")):
            return
        folder = path[:-len("index.html")].rstrip("/")
        key = f"{name}/{folder}" if folder else name
        if not there:
            self.bucket.delete(key)
            return
        import html

        to = html.escape(urllib.parse.quote(key.rpartition("/")[2]) + "/")
        self.bucket.put(key, (f'<!doctype html><meta charset=utf-8><meta http-equiv=refresh content="0;url={to}">'
                              f'<link rel=canonical href="{to}"><a href="{to}">{to}</a>').encode(),
                        content_type="text/html; charset=utf-8")

    # -- what a site stores, against its limit (design C.Q) --
    #
    # A batch reserves what it adds before writing anything: one compare-and-swap adding its
    # growth to the site's byte count, refused if that passes the site's limit. Writers at once
    # see each other's reservations, so together they can't pass it. After writing, `_done`
    # settles the count to what was actually written (deletes and shrinking files free their
    # bytes), also when a write fails partway: nothing written is left out of the count.

    def limit_of(self, iid: bytes) -> int | None:
        """The bytes this identity's site may keep here (None: no limit)."""
        from .limits import UNLIMITED

        v = self.mod.limits.value(iid, "host.bytes") if self.mod is not None else self.quota
        return None if v == UNLIMITED else v

    def usage(self, name: str) -> dict | None:
        """{"bytes": what the site keeps here, "limit": its limit (None: none), "files": how many
        files it keeps}; None: no such site."""
        store = self.resolve(name)
        site = self.kv.getc(self.NS, "site/" + store)
        return None if site is None else {"bytes": site.get("bytes", 0), "limit": self.limit_of(site["iid"]),
                                          "files": self.files_of(store, site)}

    def _size_now(self, name: str, path: str) -> int | None:
        """A file's size here (None: there's no such file)."""
        if self._bulk(path):
            raw = self.kv.get("size/" + name, path)
            return int(raw) if raw is not None else None
        old = self.kv.get("site/" + name, path)
        return None if old is None else len(old)

    def files_of(self, name: str, site: dict) -> int:
        """How many files the site keeps here (counted from its rows once, for a site from before
        they were counted)."""
        if "files" in site:
            return site["files"]
        return self.kv.count("site/" + name) + self.kv.count("size/" + name)

    def _files_limit(self, iid: bytes):
        return self.mod.limits.value(iid, "host.files") if self.mod is not None else None

    def _reserve(self, name: str, site: dict, writes) -> int:
        """Reserve what these writes ([(path, data or None)], in order) add to the site; returns
        it. Refused (and nothing reserved) past the site's limit. Heads, the identity and the
        catalog may go SLACK past it, so a full site can still publish its deletions."""
        from .limits import UNLIMITED

        sizes: dict[str, int | None] = {}
        grow = grow_files = new_files = 0
        for path, data in writes:
            old = sizes[path] if path in sizes else self._size_now(name, path)
            new = None if data is None else len(data)
            sizes[path] = new
            if (new or 0) > (old or 0):
                grow += (new or 0) - (old or 0)
                if not layout.is_mutable(path):
                    grow_files += (new or 0) - (old or 0)
            if old is None and new is not None:
                new_files += 1
            elif old is not None and new is None:
                new_files -= 1  # (net: a batch that deletes one and adds one adds none)
        if grow == 0 and new_files <= 0:
            return 0
        limit = self.limit_of(site["iid"])
        most = self._files_limit(site["iid"]) if new_files > 0 else None
        while True:
            raw = self.kv.get(self.NS, "site/" + name)
            cur = decode(raw)
            have = cur.get("bytes", 0)
            if limit is not None and (have + grow_files > limit or have + grow > limit + SLACK):
                if self.mod is not None:  # (staff see who's hitting their limit)
                    self.mod.limits.watch(site["iid"], "host.bytes", have, limit, refused=True)
                raise ServiceError("this site is full (its quota on this host)")
            files = self.files_of(name, cur)
            if most not in (None, UNLIMITED) and files + new_files > most:
                self.mod.limits.watch(site["iid"], "host.files", files, most, refused=True)
                raise ServiceError("this site has as many files as it may keep here")
            if grow == 0 or self.kv.cas(self.NS, "site/" + name, encode({**cur, "bytes": have + grow, "files": files}),
                                        raw):
                return grow

    def _done(self, name: str, site: dict, reserved: int = 0, ok: bool = True):
        """The site's record after writes: its byte count settled from what was reserved to what
        they changed (compared and swapped: another process writing the same site at once isn't
        lost). `ok`: they all went through (else only the count is settled)."""
        delta = site.pop("_delta", 0) - reserved
        fdelta = site.pop("_fdelta", 0)
        claimed = ok and self.kv.get("site/" + name, layout.IDENTITY) is not None
        while True:
            raw = self.kv.get(self.NS, "site/" + name)
            cur = decode(raw)
            new = {**cur, "bytes": max(0, cur.get("bytes", 0) + delta)}
            if fdelta or "files" not in cur:
                new["files"] = max(0, self.files_of(name, cur) + fdelta) if "files" in cur else \
                    self.files_of(name, {})  # (a site from before: counted from its rows, now written)
            if claimed:
                new["claim"] = None
            if new == cur or self.kv.cas(self.NS, "site/" + name, encode(new), raw):
                break
        self._watch(cur, new)
        if ok:
            self._authority(name, new)  # (verify and keep what's now there)

    def _watch(self, was: dict, now: dict, always: bool = False):
        """Keep staff's list of sites near their limit: only when the count is near it before or
        after (crossing in or out), so most writes cost nothing more."""
        if self.mod is None or "iid" not in now:
            return
        limit = self.limit_of(now["iid"])
        lim = self.mod.limits
        if always or lim.close(was.get("bytes", 0), limit) or lim.close(now.get("bytes", 0), limit):
            lim.watch(now["iid"], "host.bytes", now.get("bytes", 0), limit)

    def recount(self, name: str | None = None) -> list[tuple[str, int, int]]:
        """Count each site's bytes again from its files (or one site's): [(name, was, now)]. For
        counts from before writes were reserved (a batch refused partway left its earlier files
        out). Run it while the site isn't being written."""
        out = []
        for k, _ in list(self.kv.scan(self.NS, "site/")):
            store = k[5:]
            if name is not None and store != self.resolve(name):
                continue
            total = sum(len(v) for _, v in self.kv.scan("site/" + store)) + \
                sum(int(v) for _, v in self.kv.scan("size/" + store))
            files = self.files_of(store, {})
            while True:
                raw = self.kv.get(self.NS, k)
                cur = decode(raw)
                if self.kv.cas(self.NS, k, encode({**cur, "bytes": total, "files": files}), raw):
                    break
            self._watch(cur, {**cur, "bytes": total}, always=True)
            out.append((self.public_name(store), cur.get("bytes", 0), total))
        return out

    @op
    def apply(self, req):
        """{"ops": [["put", path, bytes] | ["delete", path]]}, in order."""
        ops = req["args"].get("ops")
        if not (isinstance(ops, list) and all(
                isinstance(o, list) and ((len(o) == 3 and o[0] == "put" and isinstance(o[2], bytes)
                                          and len(o[2]) <= FILE_MAX) or (len(o) == 2 and o[0] == "delete"))
                and valid_path(o[1]) for o in ops)):
            raise ServiceError("bad operations")
        ident = next((o[2] for o in ops if o[0] == "put" and o[1] == layout.IDENTITY), None)
        if any(o[0] == "delete" and o[1] == layout.IDENTITY for o in ops):
            raise ServiceError("the identity file can't be deleted")
        name, site = self._writer(req, ident)
        self._writable(site)
        self._take_write(site)
        reserved = self._reserve(name, site, [(o[1], o[2] if o[0] == "put" else None) for o in ops])
        ok = False
        try:
            for o in ops:
                self._write(name, site, o[1], o[2] if o[0] == "put" else None)
                self._screen(name, site, o[1], o[2] if o[0] == "put" else None)
            ok = True
        finally:
            self._done(name, site, reserved, ok)
        self._purge(name, [o[1] for o in ops if o[0] == "delete" or not o[1].startswith(layout.ROOT)])
        if any(layout.is_mutable(o[1]) for o in ops):
            self._changed(name)
        return len(ops)

    @op
    def put_if(self, req):
        """{"path", "data", "expect" (bytes, or None: absent)} -> whether it wrote."""
        a = req["args"]
        path, data, expect = a.get("path"), a.get("data"), a.get("expect")
        if not (valid_path(path) and isinstance(data, bytes) and len(data) <= FILE_MAX
                and (expect is None or isinstance(expect, bytes))):
            raise ServiceError("bad request")
        name, site = self._writer(req, data if path == layout.IDENTITY else None)
        self._writable(site)
        self._take_write(site)
        reserved = self._reserve(name, site, [(path, data)])
        ok = False
        try:
            ok = self._write(name, site, path, data, expect)
            if ok:
                self._screen(name, site, path, data)
        finally:
            self._done(name, site, reserved, ok)
        if ok:
            if not path.startswith(layout.ROOT):
                self._purge(name, [path])
            self._changed(name)
        return ok

    def own_file(self, account: str, iid: bytes, path: str) -> bytes | None:
        """A file of the site of `account` (a web account here, as signed in) for that account
        itself, in-process: what it doesn't keep a copy of. Moderation doesn't hide its own
        files from it -- and only from it: the site must be `account`'s and `iid`'s."""
        name = self.kv.get(self.NS, "iid/" + iid.hex())
        if name is None or not valid_path(path) or self.resolve(name.decode()) != self.resolve(account):
            return None
        return self._file(self.resolve(account), path)

    def own_put(self, account: str, iid: bytes, path: str, data: bytes) -> bool:
        """Write a file of `account`'s own site in-process, as its devices would, within its
        limit: what a moved account's site had where it was (coulomb_app.web_move). Never
        a head, the identity or the catalog: its devices write those. Whether it wrote."""
        got = self._site_of(iid)
        if (got is None or got[0] != self.resolve(account) or not valid_path(path) or layout.is_mutable(path)
                or len(data) > FILE_MAX):
            return False
        name, site = got
        self._writable(site)
        reserved = self._reserve(name, site, [(path, data)])
        ok = False
        try:
            self._write(name, site, path, data)
            self._screen(name, site, path, data)
            ok = True
        finally:
            self._done(name, site, reserved, ok)
        if not path.startswith(layout.ROOT):
            self._purge(name, [path])
        return True

    @op
    def log_head(self, req):
        """The moderation log's head, signed (`Moderation.head`; None: no log here). Anyone may
        keep it, and check later that the log still extends it (`moderation.check_head`)."""
        return self.mod.head() if self.mod is not None else None

    @op
    def log_hashes(self, req):
        """{"after": seq} -> the hashes of the entries after it (at most 1000)."""
        after = req["args"].get("after")
        if self.mod is None or not isinstance(after, int) or after < 0:
            raise ServiceError("bad request")
        return self.mod.hashes(after)

    @op
    def get(self, req):
        """{"name", "path"} -> the file, or None (unsigned: sites are public)."""
        a = req["args"]
        name, path = a.get("name"), a.get("path")
        if not (isinstance(name, str) and NAME.match(name) and valid_path(path)):
            raise ServiceError("bad request")
        if self.withheld(name, path):
            return None
        return self._reader_file(name, path)

    def _reader_file(self, name: str, path: str) -> bytes | None:
        """A site's file as readers get it: a withheld pack's stand-in, and the catalog naming
        stand-ins in place of the packs they stand for (as the bucket has them)."""
        got = self.kv.get("standin/" + name, path)
        if got is not None:
            return got
        data = self._file(name, path)
        return self._public(name, path, data) if data is not None else None

    # -- moderation (coulomb.moderation) --
    #
    # A decision about an object (a post, an image, a room) withholds every file of its owner's
    # site here that carries it: the object's own file, the packs holding it, and the published
    # pages that show it (they name it by its digest). Those paths are kept in "modsite/<name>"
    # (path -> decision), so serving costs one lookup; the site's markers ("modmark/<name>/")
    # screen what it publishes next, so a page made again with the object in it is withheld too.
    # Files are indexed by hash as they're written ("modhash"), so a decision about a hash
    # finds every identical copy at once. With a bucket (readers read it directly), a withheld
    # file is taken out of it and kept in the store ("held/<name>" for the files only the bucket
    # had), so the author still has it and a lifted decision puts it back. Nothing is lost:
    # the author's next publish, or the decision being lifted, decides what's served.

    def moderate(self, mod) -> None:
        from .limits import ATTRS

        self.mod = mod
        base = next(a for a in ATTRS if a.name == "host.bytes")  # (the configured quota is its default)
        mod.limits.register(dataclasses.replace(base, default=self.quota))
        mod.limits.born = self.born  # (New accounts: by when the site was made)
        mod.on_decision.append(self._decided)

    def _take_write(self, site: dict) -> None:
        """One write request against the site's writes an hour (design C.Q.9: a client stuck in a loop)."""
        if self.mod is None:
            return
        from .limits import LimitError

        try:
            self.mod.limits.take(site["iid"], "host.writes")
        except LimitError as e:
            raise ServiceError(f"too many writes to this site just now ({e})") from None

    def withheld(self, name: str, path: str) -> bool:
        if self.mod is None:
            return False
        if self.kv.get("modsite/" + name, path) is not None:
            return True
        s = self.kv.getc(self.NS, "site/" + name)
        return bool(s and self.mod.not_carried(s["iid"]))

    def _writable(self, site: dict):
        if self.mod is not None and self.mod.suspended(site["iid"]):
            raise ServiceError("this site is suspended on this server")

    def _markers(self, name: str) -> dict[bytes, str]:
        """{object id: decision} withheld on this site."""
        return {bytes.fromhex(k): v.decode() for k, v in self.kv.scan("modmark/" + name)}

    def _screen(self, name: str, site: dict, path: str, data: bytes | None):
        """A file just written (None: deleted): indexed by hash; withheld if it
        carries something withheld here."""
        if self.mod is None:
            return
        old = self.kv.get("modsite/" + name, path)
        if data is None:
            self.kv.delete("modsite/" + name, path)
            for k, _ in self.kv.scan("modpath/" + name, path + "\n"):
                self.kv.delete("modhash", k.split("\n", 1)[1] + "/" + name + "/" + path)
                self.kv.delete("modpath/" + name, k)
            return
        h = hashlib.sha256(data).hexdigest()
        self.kv.put("modhash", f"{h}/{name}/{path}", b"")
        self.kv.put("modpath/" + name, f"{path}\n{h}", b"")
        did = self._verdict(name, site, path, data)
        if did is not None:
            self.kv.put("modsite/" + name, path, did.encode())
            self.mod.keep(did, f"{name}/{path}", data)
            self._hold(name, path, data)
        elif old is not None:
            self.kv.delete("modsite/" + name, path)
            self._unhold(name, path)

    def _verdict(self, name: str, site: dict, path: str, data: bytes) -> str | None:
        """The decision withholding this file's content here, if one does (nothing written)."""
        if self.mod is None:
            return None
        did = self.mod.withheld_hash(hashlib.sha256(data).digest())
        if did is None:
            marks = self._markers(name)
            if marks:
                did = next((marks[o] for o in _carried(site["iid"], path, data, marks)), None)
        return did

    def _hold(self, name: str, path: str, data: bytes) -> None:
        """A withheld file out of the bucket (readers can't get it there), kept in the store."""
        if self.bucket is None:
            return
        if self._bulk(path):
            self.kv.put("held/" + name, path, data)
            self._recent.drop((name, path))
        self.bucket.under(name + "/").delete(path)
        self._folder_redirect(name, path, False)
        self._stand_in(name, path, data)

    def _unhold(self, name: str, path: str) -> None:
        """A file no longer withheld: back in the bucket."""
        if self.bucket is None:
            return
        if self._bulk(path):
            data = self.kv.get("held/" + name, path)
            if data is None:
                return
            self.bucket.under(name + "/").put(path, data, _object_type(path, data))
            self.kv.delete("held/" + name, path)
            self._stand_out(name, path)
        else:
            data = self.kv.get("site/" + name, path)
            if data is None:
                return
            self.bucket.under(name + "/").put(path, self._public(name, path, data))
        self._folder_redirect(name, path, True)

    # A pack can't be edited (readers check it against its digest), and a site's older records
    # are only in packs (`sync.packed_record`), so a withheld pack out of the bucket would hide
    # every other record in it too. In its place goes a stand-in: the same items less what's
    # withheld, a pack of its own digest ("standin/<name>": its path -> bytes, also in the
    # bucket), which the bucket's copy of the catalog names instead ("standfor/<name>": the
    # withheld pack's path -> {"path", "d", "size"} of its stand-in, or {} when nothing in it
    # is left to stand in). The store keeps the catalog as the site wrote it.

    def _stand_in(self, name: str, path: str, data: bytes) -> None:
        if not _is_pack(path) or self.bucket is None or self.mod is None:
            return
        from .ids import object_id
        from .pack import PackError, make_pack, open_pack, pack_path

        site = self.kv.getc(self.NS, "site/" + name)
        try:
            items = open_pack(data)
        except PackError:
            items = []
        marks = self._markers(name)

        def out(kind, b):
            return kind in ("record", "blob") and (
                object_id(site["iid"], kind, b) in marks
                or self.mod.withheld_hash(hashlib.sha256(b).digest()) is not None)

        kept = [(k, b) for k, b in items if not out(k, b)]
        self._stand_out(name, path, refresh=False)
        entry: dict = {}
        if kept and len(kept) < len(items):  # (all of it left out, or none of it: nothing stands in)
            d2, data2 = make_pack(kept)
            p2 = pack_path(d2)
            self.kv.put("standin/" + name, p2, data2)
            if self.kv.get("size/" + name, p2) is None:  # (not one of the site's own packs already)
                self.bucket.under(name + "/").put(p2, data2, _object_type(p2, data2))
            entry = {"path": p2, "d": d2, "size": len(data2)}
        self.kv.put("standfor/" + name, path, encode(entry))
        self._refresh_catalog(name)

    def _stand_out(self, name: str, path: str, refresh: bool = True) -> None:
        """A pack no longer withheld, or gone: its stand-in goes, and the catalog names it again."""
        raw = self.kv.get("standfor/" + name, path)
        if raw is None:
            return
        self.kv.delete("standfor/" + name, path)
        p2 = decode(raw).get("path")
        if p2 and not any(decode(v).get("path") == p2 for _, v in self.kv.scan("standfor/" + name)):
            self.kv.delete("standin/" + name, p2)
            if self.bucket is not None and self.kv.get("size/" + name, p2) is None:
                self.bucket.under(name + "/").delete(p2)
        if refresh:
            self._refresh_catalog(name)

    def _refresh_catalog(self, name: str) -> None:
        from .pack import CATALOG

        data = self.kv.get("site/" + name, CATALOG)
        if data is not None and self.bucket is not None:
            self.bucket.under(name + "/").put(CATALOG, self._public(name, CATALOG, data))

    def _public(self, name: str, path: str, data: bytes) -> bytes:
        return public_catalog(self.kv, name, path, data)

    def hosts(self, iid: bytes) -> bool:
        """Whether the identity has a site here (made with one of this server's invites)."""
        return self._site_of(iid) is not None

    def _site_of_name(self, name: str) -> dict | None:
        """A site's record, by any name it has had."""
        return self.kv.getc(self.NS, "site/" + self.resolve(name)) if isinstance(name, str) and NAME.match(name) else None

    def find(self, prefix: str, limit: int = 20) -> list[dict]:
        """Sites whose name (the one each was made with) starts with `prefix`, by name, `limit` at
        most: [{"name", "store", "iid", "bytes"}] (one indexed read, however many there are)."""
        prefix = (prefix or "").strip().lower()
        if prefix and not re.fullmatch(r"[a-z0-9-]{1,32}", prefix):
            return []
        stores = [k[5:] for k, _ in self.kv.scan(self.NS, "site/" + prefix, limit=limit)]
        stores += [v.decode() for _, v in self.kv.scan(self.NS, "alias/" + prefix, limit=limit)]  # (renamed ones)
        out, seen = [], set()
        for store in sorted(set(stores)):
            s = self.kv.getc(self.NS, "site/" + store)
            if s is not None and store not in seen:
                seen.add(store)
                out.append({"name": self.public_name(store), "store": store, "iid": s["iid"],
                            "bytes": s.get("bytes", 0)})
        return sorted(out, key=lambda x: x["name"])[:limit]

    def site_name(self, iid: bytes) -> str | None:
        """The name an identity's site here goes by now (None: none here)."""
        got = self._site_of(iid)
        return self.public_name(got[0]) if got else None

    def _site_of(self, iid: bytes) -> tuple[str, dict] | None:
        mine = self.kv.get(self.NS, "iid/" + iid.hex())
        if mine is None:
            return None
        name = mine.decode()
        site = self.kv.getc(self.NS, "site/" + name)
        return (name, site) if site else None

    def _paths(self, name: str) -> list[str]:
        return [k for k, _ in self.kv.scan("site/" + name)] + [k for k, _ in self.kv.scan("size/" + name)]

    def _decided(self, d: dict, on: bool):
        kind, did = d["kind"], d["id"]
        if kind in ("object", "room"):
            got = self._site_of(d["owner"])
            if got is None:
                return  # (not on this host: the other roles don't carry it)
            name, site = got
            if on:
                oids = [d["subject"], *self._embeds(name, d["subject"])]
                for o in oids[1:]:
                    self.mod.include(did, o)
                for o in oids:
                    self.kv.put("modmark/" + name, o.hex(), did.encode())
                marks = {o: did for o in oids}
                for path in self._paths(name):
                    if not _candidate(path, marks):
                        continue
                    data = self._file(name, path)
                    if data is not None and any(True for _ in _carried(site["iid"], path, data, marks)):
                        self.kv.put("modsite/" + name, path, did.encode())
                        self.mod.keep(did, f"{name}/{path}", data)
                        self._hold(name, path, data)
                        self._purge_root(name, path)  # (or the edge keeps serving it)
            else:
                for k, v in self.kv.scan("modmark/" + name):
                    if v.decode() == did:
                        self.kv.delete("modmark/" + name, k)
                self._release(name, site, did)
        elif kind == "hash":
            prefix = d["subject"].hex() + "/"
            names = set()
            for k, _ in self.kv.scan("modhash", prefix):
                name, _, path = k[len(prefix):].partition("/")
                names.add(name)
                if on:
                    self.kv.put("modsite/" + name, path, did.encode())
                    data = self._file(name, path)
                    if data is not None:
                        self.mod.keep(did, f"{name}/{path}", data)
                        self._hold(name, path, data)
                    self._purge_root(name, path)
            if not on:
                for name in names:
                    got = self.kv.getc(self.NS, "site/" + name)
                    if got:
                        self._release(name, got, did)
        elif kind == "identity" and on:  # (suspended or blocked: none of its site is served)
            got = self._site_of(d["subject"])
            if got is not None:
                self._purge_site(got[0])
        self._changed_all(d)

    def _purge_root(self, name: str, path: str) -> None:
        """A withheld file, content-addressed ones included (they were cached)."""
        if self.cdn is not None:
            self.cdn.urls([self.site_url(name) + path])

    def _release(self, name: str, site: dict, did: str):
        """Paths a lifted decision withheld: served again, unless something else still holds them."""
        for path, v in list(self.kv.scan("modsite/" + name)):
            if v.decode() == did:
                self.kv.delete("modsite/" + name, path)
                data = self._file(name, path)
                if data is not None:
                    self._screen(name, site, path, data)
                    if self.kv.get("modsite/" + name, path) is None:
                        self._unhold(name, path)
                        self._purge_root(name, path)

    def _embeds(self, name: str, oid: bytes) -> list[bytes]:
        """The objects a record embeds (a post's images): withheld with it."""
        from .codec import decode
        from .ids import is_oid

        data = self._file(name, layout.obj(oid))
        try:
            rec = decode(data) if data else None
        except ValueError:
            return []
        return [o for o in record_objects(rec) if is_oid(o)]

    def _changed_all(self, d: dict):
        got = self._site_of(d["owner"]) if d.get("owner") else None
        if got is not None:
            self._changed(got[0])

    def reindex(self) -> int:
        """Index every file by hash (for sites written before moderation was on)."""
        n = 0
        for s in self.sites():
            site = self.kv.getc(self.NS, "site/" + s["store"])
            for path in self._paths(s["store"]):
                data = self._file(s["store"], path)
                if data is not None:
                    self._screen(s["store"], site, path, data)
                    n += 1
        return n

    # -- serving sites (GET /s/<name>/<path>) --

    def serve(self, rest: str) -> tuple[int, dict, bytes]:
        name, slash, path = rest.partition("/")
        if not NAME.match(name):
            return 404, dict(SITE_HEADERS), b""
        if not slash:  # (the site's address without its slash: its pages' links need it)
            return 301, {"Location": f"{name}/", "Cache-Control": "max-age=3600", **SITE_HEADERS}, b""
        name = self.resolve(name)
        if path == "" or path.endswith("/"):
            path += "index.html"
        if valid_path(path) and self.withheld(name, path):
            return 451, {"Cache-Control": "no-cache", "Content-Type": "text/plain; charset=utf-8", **SITE_HEADERS}, \
                b"Not available on this server."
        data = self._reader_file(name, path) if valid_path(path) else None
        if data is None and valid_path(path + "/index.html") and self._file(name, path + "/index.html") is not None:
            last = urllib.parse.quote(path.rpartition("/")[2])  # (a folder, without its slash)
            return 301, {"Location": f"{last}/", "Cache-Control": "max-age=3600", **SITE_HEADERS}, b""
        if data is None:
            return 404, {"Cache-Control": "no-cache", **SITE_HEADERS}, b""
        return 200, {"Content-Type": layout.content_type(path),
                     "Cache-Control": layout.cache_control(path, self.cdn is not None),
                     **SITE_HEADERS, **(NOINDEX if self.unindexed(name) else {})}, data

    # -- a site's owner asking not to be indexed (their profile's "index": false, coulomb.profiles) --

    def unindexed(self, store: str) -> bool:
        return self.kv.get(self.NS, "noindex/" + store) is not None

    def set_indexed(self, name: str, on: bool):
        """Whether search engines are asked not to index a site's files here (X-Robots-Tag; its
        pages say so themselves too). Told by those who read the site's profile."""
        store = self.resolve(name)
        if on:
            self.kv.delete(self.NS, "noindex/" + store)
        elif not self.unindexed(store):
            self.kv.put(self.NS, "noindex/" + store, b"1")


def _is_pack(path: str) -> bool:
    return path.startswith(layout.ROOT + "p/") and not path.endswith("catalog.cbor")


def public_catalog(kv: KV, name: str, path: str, data: bytes) -> bytes:
    """The catalog as readers get it (`Host._stand_in`): withheld packs' stand-ins in their
    place, and none for a pack with nothing left to stand in. Any other file: as it is."""
    from .pack import CATALOG, make_catalog, pack_path

    if path != CATALOG:
        return data
    subs = {k: decode(v) for k, v in kv.scan("standfor/" + name)}
    if not subs:
        return data
    try:
        c = decode(data, 4 * 1024 * 1024)
        packs = c["packs"]
        assert isinstance(packs, list)
    except (ValueError, KeyError, TypeError, AssertionError):
        return data
    out = []
    for e in packs:
        sub = subs.get(pack_path(e["d"])) if isinstance(e, dict) and isinstance(e.get("d"), bytes) else None
        if sub is None:
            out.append(e)
        elif sub.get("d"):
            out.append({**e, "d": sub["d"], "size": sub["size"]})
    return make_catalog(out)


def _candidate(path: str, marks: dict) -> bool:
    """Whether a file may carry a marked object: the object's own file, a
    pack, or a published page (not the repository's other files: commits
    and tree nodes name objects but hold none of their content)."""
    if path.startswith(layout.ROOT + "p/"):
        return not path.endswith("catalog.cbor")
    if path.startswith(layout.ROOT):
        return any(path == layout.obj(o) for o in marks)
    return True


def _carried(owner: bytes, path: str, data: bytes, marks: dict):
    """The marked objects this file carries."""
    from .ids import b32, object_id, split_oid
    from .pack import PackError, open_pack

    if not _candidate(path, marks):
        return
    if path.startswith(layout.ROOT + "p/"):
        try:
            items = open_pack(data)
        except PackError:
            return
        ids = set()
        for kind, b in items:
            if kind in ("record", "blob"):
                ids.add(object_id(owner, kind, b))
        yield from (o for o in marks if o in ids)
        return
    for o in marks:
        digest = split_oid(o)[1]
        if path == layout.obj(o) or b32(digest) in path or digest in data or b32(digest).encode() in data:
            yield o


def _active(auth) -> dict[bytes, bytes]:
    return {w: g["device"] for w, g in auth.writers.items() if g.get("end") is None and g.get("device")}


# --- the client side --------------------------------------------------------------------------

class HostTarget:
    """Publish to a content host: puts and deletes are batched (sent at
    `finish`, before a `put_if`, or once a batch is big); `put_if` is the
    host's compare-and-swap; `read` reads back what the site holds. With an
    invite code, the site is claimed first (claiming again is harmless)."""

    def __init__(self, service: dict, site: str, signer: Callable[[], tuple] | None, net=None,
                 code: bytes | None = None, name: str | None = None):
        self.svc, self.site, self.signer, self.code = service, site, signer, code
        self.net = net
        self.site_name = name or site.rstrip("/").rsplit("/", 1)[-1]
        self.name = f"host:{site}"
        self.writes: list[str] = []
        self.deletes: list[str] = []
        self._ops: list[list] = []
        self._size = 0
        self._claimed = code is None

    def _net(self):
        if self.net is None:
            from .services import HttpNet

            self.net = HttpNet(timeout=120)
        return self.net

    def _call(self, op: str, args: dict):
        if self.signer is None:
            raise ServiceError("this device can't sign for the identity")
        return call(self._net(), self.svc, op, args, self.signer())

    def claim(self) -> dict:
        device = self.signer()[0]
        out = self._call("claim", {"device": device.public, "code": self.code or b"", "name": self.site_name})
        self._claimed = True
        return out

    def put(self, path: str, data: bytes) -> None:
        self._ops.append(["put", path, bytes(data)])
        self._size += len(data)
        self.writes.append(path)
        if self._size >= BATCH_BYTES:
            self.finish()

    def delete(self, path: str) -> None:
        self._ops.append(["delete", path])
        self.deletes.append(path)

    def finish(self):
        if not self._claimed:
            self.claim()
        batch, size = [], 0
        for o in self._ops:
            n = len(o[2]) if o[0] == "put" else 0
            if batch and size + n > BATCH_BYTES:
                self._call("apply", {"ops": batch})
                batch, size = [], 0
            batch.append(o)
            size += n
        if batch:
            self._call("apply", {"ops": batch})
        self._ops, self._size = [], 0

    def put_if(self, path: str, data: bytes, expect: bytes | None) -> bool:
        self.finish()
        ok = bool(self._call("put_if", {"path": path, "data": bytes(data), "expect": expect}))
        if ok:
            self.writes.append(path)
        return ok

    def read(self, path: str) -> bytes | None:
        self.finish()
        return call(self._net(), self.svc, "get", {"name": self.site_name, "path": path})


class SitesCopy:
    """Every site's files under `<root>/<name>/` (the name it was made with), as the host holds
    them: moderation decisions don't apply. Trouble writing is logged and never fails a write."""

    def __init__(self, root):
        from pathlib import Path

        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, name: str, path: str):
        p = (self.root / name / path).resolve()
        if not (NAME.match(name) and p.is_relative_to(self.root / name)):
            raise ValueError(f"not a site's path: {name}/{path}")
        return p

    def write(self, name: str, path: str, data: bytes | None):
        from .durable import write_atomic

        try:
            p = self._path(name, path)
            if data is None:
                p.unlink(missing_ok=True)
            else:
                p.parent.mkdir(parents=True, exist_ok=True)
                write_atomic(p, data, 0o644)
        except (OSError, ValueError) as e:
            import sys

            print(f"host: copying {name}/{path}: {e}", file=sys.stderr, flush=True)

    def fill(self, name: str, paths, read):
        """The site's files as listed, and none besides (those left from before go)."""
        keep = set()
        for path in paths:
            data = read(path)
            if data is not None:
                self.write(name, path, data)
                keep.add(path)
        top = self.root / name
        if top.is_dir():
            for f in [f for f in top.rglob("*") if f.is_file()]:
                if f.relative_to(top).as_posix() not in keep:
                    f.unlink(missing_ok=True)

    def drop(self, name: str):
        import shutil

        if NAME.match(name):
            shutil.rmtree(self.root / name, ignore_errors=True)
