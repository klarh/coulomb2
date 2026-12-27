"""Fetchers (reading remote repositories) and targets (publishing files).

Core code never talks to the network directly: it takes a Fetcher, so hostile
byte streams are testable offline (design §13).
"""

from __future__ import annotations

import collections
import contextlib
import contextvars
import datetime
import hashlib
import hmac
import itertools
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.error
import urllib.request
from pathlib import Path
from typing import Protocol


class FetchError(IOError):
    """No usable response: the network is down, the host unreachable, or (an
    HttpError) the host answered with an error status."""


class HttpError(FetchError):
    """The host answered, with an error status (401/403: credentials refused)."""

    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


class PushRejected(IOError):
    """The target refused an update because it changed underneath us (a git
    push that isn't a fast-forward): another device won a race (C.D)."""


RESPONSE_MAX = 80 * 1024 * 1024  # (above the largest pack)


def http_request(method: str, url: str, headers: dict | None = None, body: bytes | None = None,
                 timeout: float = 30, allow=None) -> tuple[int, bytes]:
    """The one place the core speaks HTTP: (status, body bytes); raises
    FetchError only when no response arrived, or a body passes RESPONSE_MAX.
    urllib natively; synchronous XMLHttpRequest under Pyodide (a browser has
    no sockets), see `webio`. `allow(url)`: whether a redirect may go there."""
    status, _, data = http_fetch(method, url, headers, body, timeout, allow)
    return status, data


def http_fetch(method: str, url: str, headers: dict | None = None, body: bytes | None = None,
               timeout: float = 30, allow=None) -> tuple[int, dict, bytes]:
    """`http_request`, with the answer's headers (lower-case names; in a browser, only
    those a cross-origin page may read: Cache-Control, Last-Modified, ...)."""
    import sys

    if sys.platform == "emscripten":
        from .webio import xhr_fetch

        return xhr_fetch(method, url, headers or {}, body, timeout)
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    opener = urllib.request.build_opener(_Redirects(allow)) if allow else None
    try:
        with (opener.open if opener else urllib.request.urlopen)(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, _read(r, url)
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, _read(e, url)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise FetchError(f"{method} {url}: {e}") from e


def _read(r, url: str) -> bytes:
    data = r.read(RESPONSE_MAX + 1)
    if len(data) > RESPONSE_MAX:
        raise FetchError(f"{url}: response too large")
    return data


def public_request(method: str, url: str, headers: dict | None = None, body: bytes | None = None,
                   timeout: float = 10) -> tuple[int, bytes]:
    """`http_request` to a URL that anyone may name (a push endpoint, a
    webhook): https only, no redirects, and only to a public address, checked
    on the connection itself (so a name that resolves elsewhere at connect
    time, or a redirect, can't point this server at itself or its network)."""
    status, _, data = public_fetch(method, url, headers, body, timeout)
    return status, data


def public_fetch(method: str, url: str, headers: dict | None = None, body: bytes | None = None,
                 timeout: float = 10, most: int = RESPONSE_MAX) -> tuple[int, dict, bytes]:
    """`public_request`, with the answer's headers (lower-case names) and at most `most`
    bytes of its body (more: FetchError)."""
    import http.client
    import ipaddress
    import socket
    import ssl

    u = urllib.parse.urlsplit(url)
    if u.scheme != "https" or not u.hostname:
        raise FetchError(f"{url}: https only")

    def public(ip: str) -> bool:
        a = ipaddress.ip_address(ip.split("%")[0])
        return (getattr(a, "ipv4_mapped", None) or a).is_global

    class Conn(http.client.HTTPSConnection):
        def connect(self):  # (to the addresses checked: resolving again could give others)
            err: OSError = FetchError(f"{url}: not a public address")
            for fam, kind, proto, _, addr in socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM):
                if not public(addr[0]):
                    continue
                s = socket.socket(fam, kind, proto)
                s.settimeout(self.timeout)
                try:
                    s.connect(addr)
                except OSError as e:
                    s.close()
                    err = e
                    continue
                self.sock = self._context.wrap_socket(s, server_hostname=self.host)
                return
            raise err

    conn = Conn(u.hostname, u.port or 443, timeout=timeout, context=ssl.create_default_context())
    try:
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        data = r.read(most + 1)
        if len(data) > most:
            raise FetchError(f"{url}: response too large")
        return r.status, {k.lower(): v for k, v in r.getheaders()}, data
    except (http.client.HTTPException, OSError) as e:
        if isinstance(e, FetchError):
            raise
        raise FetchError(f"{method} {url}: {e}") from e
    finally:
        conn.close()


class _Redirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow):
        self.allow = allow

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.allow(newurl):
            raise FetchError(f"{req.full_url}: redirected to {newurl}, which isn't allowed")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Fetcher(Protocol):
    def get(self, url: str, mutable: bool = False) -> bytes | None:
        """Bytes at url, None for not-found; raise FetchError otherwise."""


class DirFetcher:
    """Maps location base URLs to local directories (tests, file mirrors).
    Records every request in .log so tests can assert what was fetched."""

    def __init__(self, mapping: dict[str, str | Path]):
        self.mapping = {k: Path(v) for k, v in mapping.items()}
        self.log: list[str] = []

    def get(self, url: str, mutable: bool = False) -> bytes | None:
        self.log.append(url)
        for base, d in self.mapping.items():
            if url.startswith(base):
                p = d / url[len(base) :]
                try:
                    return p.read_bytes()
                except FileNotFoundError:
                    return None
        if url.startswith("file://"):
            try:
                return Path(url[7:]).read_bytes()
            except FileNotFoundError:
                return None
        raise FetchError(f"no mapping for {url}")


# --- being polite to the hosts we read (GitHub Pages above all: each request there counts) ---
POLL_START_S = 20  # a polled file that hasn't changed: checked no sooner than this, then twice that, ...
POLL_MAX_S = 30 * 60  # ... up to this (a change, or a read that isn't a poll, starts again)
MAX_AGE_MOST_S = 3600  # a host's own Cache-Control max-age is kept to, up to this
WAIT_FIRST_S, WAIT_MOST_S = 60, 3600  # a host answering 429/503 with no Retry-After: left this long, doubling
KEPT_MOST, KEPT_BODY_MOST = 4096, 256 * 1024  # (mutable files remembered, and the largest one)

_polling = contextvars.ContextVar("coulomb_polling", default=False)


@contextlib.contextmanager
def polling():
    """Reads in here are a background poll (a sync on a timer), not someone asking: a
    mutable file read lately -- by any account in this process -- is taken as it was,
    and one that keeps coming back unchanged is asked for less and less often."""
    token = _polling.set(True)
    try:
        yield
    finally:
        _polling.reset(token)


_fresh = contextvars.ContextVar("coulomb_fresh", default=False)


@contextlib.contextmanager
def fresh():
    """Reads in here want what the host has now, whatever it said about caching: told
    something changed (a ping), we look once ourselves (still conditionally)."""
    token = _fresh.set(True)
    try:
        yield
    finally:
        _fresh.reset(token)


class _Seen:
    __slots__ = ("at", "data", "etag", "fresh", "modified", "status", "unchanged")

    def __init__(self, at, status, data, etag, modified, fresh, unchanged):
        self.at, self.status, self.data = at, status, data
        self.etag, self.modified, self.fresh, self.unchanged = etag, modified, fresh, unchanged


class Polite:
    """What this process has learned reading mutable files (heads, identities) over HTTP,
    shared by every fetcher in it, so many accounts following one site cost one request:
    each file's last answer, its validators (ETag, Last-Modified: asked again
    conditionally) and freshness (the host's max-age), how often it's come back the same;
    and hosts that asked us to wait (429/503, Retry-After)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.seen: collections.OrderedDict[str, _Seen] = collections.OrderedDict()
        self.waits: dict[str, tuple[float, float]] = {}  # host -> (until, how long last time)

    def clear(self):
        with self.lock:
            self.seen.clear()
            self.waits.clear()

    def kept(self, url: str, now: float, poll: bool) -> _Seen | None:
        """The answer to give without asking, if there's one."""
        with self.lock:
            s = self.seen.get(url)
        if s is None:
            return None
        if s.status == 200 and now < s.at + s.fresh:  # (the host said it's good this long)
            return s
        if poll:
            from .layout import EDGE_HEAD_S

            wait = EDGE_HEAD_S  # (what any reader here fetched this recently)
            if s.unchanged:
                wait = max(wait, min(POLL_MAX_S, POLL_START_S * 2 ** (s.unchanged - 1)))
            if now < s.at + wait:
                return s
        return None

    def expire(self, prefix: str):
        """Told something under `prefix` changed (a relay said so): what's kept of it is asked
        for again at the next read, poll or not (conditionally: the copy stays till then)."""
        with self.lock:
            for url, s in self.seen.items():
                if url.startswith(prefix):
                    s.at, s.fresh, s.unchanged = 0.0, 0.0, 0

    def validators(self, url: str) -> dict:
        with self.lock:
            s = self.seen.get(url)
        if s is None or s.status != 200:
            return {}
        out = {}
        if s.etag:
            out["If-None-Match"] = s.etag
        if s.modified:
            out["If-Modified-Since"] = s.modified
        return out

    def keep(self, url: str, now: float, status: int, data: bytes | None, headers: dict) -> _Seen:
        """(After an answer: 200, 304, or 404/410.) What to say now."""
        with self.lock:
            was = self.seen.pop(url, None)
            if status == 304:
                if was is None:  # (let go meanwhile: asked again, unconditionally, next time)
                    raise FetchError(f"{url}: not modified, but no longer held")
                status, data = was.status, was.data
            same = was is not None and was.status == status and was.data == data
            s = _Seen(now, status, data, headers.get("etag"), headers.get("last-modified"),
                      _max_age(headers.get("cache-control", "")) if status == 200 else 0.0,
                      (was.unchanged + 1) if same else 0)
            if data is None or len(data) <= KEPT_BODY_MOST:
                self.seen[url] = s
                while len(self.seen) > KEPT_MOST:
                    self.seen.popitem(last=False)
            return s

    def waiting(self, host: str, now: float) -> bool:
        with self.lock:
            w = self.waits.get(host)
        return w is not None and now < w[0]

    def wait(self, host: str, now: float, retry_after: str | None):
        with self.lock:
            last = self.waits.get(host, (0.0, 0.0))[1]
            how = _retry_after(retry_after, now)
            if how is None:
                how = min(WAIT_MOST_S, max(WAIT_FIRST_S, last * 2))
            self.waits[host] = (now + min(how, WAIT_MOST_S), how)

    def answered(self, host: str):
        with self.lock:
            self.waits.pop(host, None)


def _max_age(cc: str) -> float:
    parts = [x.strip().lower() for x in cc.split(",")]
    if any(x in ("no-cache", "no-store") for x in parts):
        return 0.0
    for x in parts:
        if x.startswith("max-age="):
            try:
                return float(min(MAX_AGE_MOST_S, max(0, int(x[8:]))))
            except ValueError:
                return 0.0
    return 0.0


def _retry_after(v: str | None, now: float) -> float | None:
    if not v:
        return None
    v = v.strip()
    if v.isdigit():
        return float(v)
    try:
        import email.utils

        return max(0.0, email.utils.parsedate_to_datetime(v).timestamp() - now)
    except (TypeError, ValueError):
        return None


POLITE = Polite()


class HttpFetcher:
    def __init__(self, timeout: float = 30, user_agent: str = "coulomb/0.9", allow=None, polite: Polite | None = None):
        """`allow(url)`: whether to fetch from there (and follow redirects there).
        `polite`: what's shared about the hosts read (POLITE: this process's)."""
        self.timeout = timeout
        self.user_agent = user_agent
        self.allow = allow
        self.polite = polite or POLITE
        self.log: list[str] = []

    def get(self, url: str, mutable: bool = False) -> bytes | None:
        import sys

        self.log.append(url)
        if self.allow and not self.allow(url):
            raise FetchError(f"{url}: not allowed from here")
        if url.startswith("file://"):
            try:
                return Path(url[7:]).read_bytes()
            except FileNotFoundError:
                return None
        now = time.time()
        host = urllib.parse.urlsplit(url).netloc
        kept = self.polite.kept(url, now, _polling.get()) if mutable and not _fresh.get() else None
        if kept is not None:
            return kept.data
        if self.polite.waiting(host, now):
            with self.polite.lock:
                was = self.polite.seen.get(url) if mutable else None
            if was is not None:
                return was.data
            raise HttpError(f"{url}: {host} asked us to wait", 429)
        headers = {"User-Agent": self.user_agent}
        ask = url
        if mutable:  # defeat caches that ignore Cache-Control on mutable heads. In windows of a
            # few seconds, so readers of one site share a cached copy (a CDN's, or a static
            # host's) instead of each asking the origin: at most that much behind
            from .layout import EDGE_HEAD_S

            window = EDGE_HEAD_S * 1000
            ask += ("&" if "?" in url else "?") + f"_={int(now * 1000) // window * window}"
            if sys.platform != "emscripten":  # (a browser's cross-origin request can't add these)
                headers.update(self.polite.validators(url))
        status, got, data = http_fetch("GET", ask, headers, timeout=self.timeout, allow=self.allow)
        if status in (429, 503):
            self.polite.wait(host, now, got.get("retry-after"))
            raise HttpError(f"{url}: HTTP {status}", status)
        self.polite.answered(host)
        if mutable and status in (200, 304, 404, 410):
            return self.polite.keep(url, now, 404 if status == 410 else status,
                                    None if status in (404, 410) else data, got).data
        if status in (404, 410):
            return None
        if status != 200:
            raise HttpError(f"{url}: HTTP {status}", status)
        return data


class Target(Protocol):
    """Where a device publishes. Optional: `put_if(path, data, expect)` --
    write only if the current bytes are `expect` (None: absent); returns
    whether it wrote (compare-and-swap for view heads, C.D)."""

    name: str

    def put(self, path: str, data: bytes) -> None: ...
    def delete(self, path: str) -> None: ...


class MirrorFetcher:
    """Reads URLs under one of `locations` from the target a device publishes
    to (`read(path)`), so a publish round confirms against what it just wrote,
    with no CDN cache in between. Other URLs go to `inner`."""

    def __init__(self, inner, locations: list[str], read):
        self.inner, self.read = inner, read
        self.locations = [u if u.endswith("/") else u + "/" for u in locations]
        self.log = getattr(inner, "log", [])

    def here(self, url: str) -> bool:
        here = getattr(self.inner, "here", None)
        return here is not None and here(url)

    def get(self, url: str, mutable: bool = False) -> bytes | None:
        for base in self.locations:
            if url.startswith(base):
                self.log.append(url)
                return self.read(url[len(base):])
        return self.inner.get(url, mutable)


def round_fetcher(target, locations: list[str], inner=None):
    """The fetcher for `Repo.sync_publish` to `target`: a target that can
    read back what it holds (`read(path)`: a directory, git tree, GitHub
    repository) is read directly; others through `inner` over HTTP."""
    inner = inner or HttpFetcher()
    read = getattr(target, "read", None)
    return MirrorFetcher(inner, locations, read) if read is not None else inner


class DirTarget:
    """Publish into a local directory (servable by any static host, or a git tree)."""

    def __init__(self, path: str | Path, name: str | None = None):
        self.root = Path(path)
        self.name = name or f"dir:{self.root.resolve()}"
        self.writes: list[str] = []
        self.deletes: list[str] = []

    def put(self, path: str, data: bytes) -> None:
        from .durable import write_atomic

        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(p, data, 0o644)  # (published: anyone may read it; whole and durable)
        self.writes.append(path)

    def delete(self, path: str) -> None:
        try:
            (self.root / path).unlink()
            self.deletes.append(path)
        except FileNotFoundError:
            pass

    def read(self, path: str) -> bytes | None:
        try:
            return (self.root / path).read_bytes()
        except (FileNotFoundError, IsADirectoryError):
            return None

    def put_if(self, path: str, data: bytes, expect: bytes | None) -> bool:
        """Compare-and-swap under an exclusive lock file next to the target
        (atomic among processes sharing this directory)."""
        import fcntl

        lock = self.root / ".coulomb-lock"
        self.root.mkdir(parents=True, exist_ok=True)
        with open(lock, "a+b") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                p = self.root / path
                cur = p.read_bytes() if p.exists() else None
                if cur != expect:
                    return False
                self.put(path, data)
                return True
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)


class TargetConflict(IOError):
    """The target holds content that isn't ours to overwrite."""


class FolderTarget(DirTarget):
    """A local folder that holds one identity's site, with safeguards for a
    folder people also use for other things:

      * The folder is claimed with a marker file (`.coulomb-site.json`)
        naming the identity. A folder claimed by another identity is refused.
      * An unclaimed folder must be empty (hidden entries such as `.git` don't
        count), unless `adopt=True`. Adopting records the files that were
        already there. Before such a file is first replaced or deleted, it
        is copied to `.coulomb-backup/<time>/<path>`, so nothing that
        existed before is lost.
      * Paths are checked to stay inside the folder and away from the marker
        and backups.

    `inspect(path)` reports what a folder holds before it's used."""

    MARK = ".coulomb-site.json"
    BACKUP = ".coulomb-backup"
    ADOPT_LIMIT = 20_000  # files: more than that isn't a site folder

    def __init__(self, path: str | Path, owner: str, adopt: bool = False, name: str | None = None):
        super().__init__(Path(path).expanduser(), name)
        self.owner, self.adopt = owner, adopt
        self._mark: dict | None = None
        self._dirty = False
        self._stamp: str | None = None

    @classmethod
    def inspect(cls, path: str | Path, limit: int = 5) -> dict:
        """{"state": "missing" | "empty" | "claimed" | "occupied", "owner",
        "sample": a few existing paths, "more": bool}."""
        root = Path(path).expanduser()
        if not root.exists():
            return {"state": "missing", "owner": None, "sample": [], "more": False}
        if not root.is_dir():
            raise TargetConflict(f"{root} is a file, not a folder")
        mark = root / cls.MARK
        if mark.is_file():
            try:
                owner = json.loads(mark.read_text()).get("identity")
            except ValueError:
                owner = None
            return {"state": "claimed", "owner": owner, "sample": [], "more": False}
        sample = []
        for p in cls._files(root):
            sample.append(p)
            if len(sample) > limit:
                return {"state": "occupied", "owner": None, "sample": sample[:limit], "more": True}
        return {"state": "occupied" if sample else "empty", "owner": None, "sample": sample, "more": False}

    @staticmethod
    def _files(root: Path):
        """Relative paths of the folder's visible files (hidden entries skipped)."""
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for f in sorted(filenames):
                if not f.startswith("."):
                    yield str((Path(dirpath) / f).relative_to(root).as_posix())

    def _claim(self) -> dict:
        if self._mark is not None:
            return self._mark
        info = self.inspect(self.root)
        if info["state"] == "claimed":
            if info["owner"] != self.owner:
                raise TargetConflict(f"{self.root} holds the site of another identity ({info['owner']})")
            self._mark = json.loads((self.root / self.MARK).read_text())
            return self._mark
        mark = {"identity": self.owner, "created": int(time.time() * 1000)}
        if info["state"] == "occupied":
            if not self.adopt:
                more = ", …" if info["more"] else ""
                raise TargetConflict(f"{self.root} already has files ({', '.join(info['sample'])}{more}): choose "
                                     "an empty folder, or allow using it (existing files are backed up first)")
            pre = []
            for p in self._files(self.root):
                pre.append(p)
                if len(pre) > self.ADOPT_LIMIT:
                    raise TargetConflict(f"{self.root} has more than {self.ADOPT_LIMIT} files: choose a site folder")
            mark["adopted"] = mark["created"]
            mark["preexisting"] = pre
        self.root.mkdir(parents=True, exist_ok=True)
        self._mark = mark
        self._write_mark()
        return mark

    def _write_mark(self):
        from .durable import write_atomic

        write_atomic(self.root / self.MARK, json.dumps(self._mark).encode(), 0o644)
        self._dirty = False

    def _check(self, path: str):
        parts = Path(path).parts
        if (not path or Path(path).is_absolute() or ".." in parts or "\\" in path
                or parts[0] in (self.MARK, self.BACKUP, ".coulomb-lock")):
            raise TargetConflict(f"refusing to write {path!r} outside the site")

    def _protect(self, path: str, data: bytes | None):
        """Back up a file that was there before we adopted the folder, the
        first time we'd replace (with different bytes) or delete it."""
        mark = self._claim()
        pre = mark.get("preexisting")
        if not pre or path not in pre:
            return
        p = self.root / path
        if p.is_file() and (data is None or p.read_bytes() != data):
            if self._stamp is None:
                self._stamp = time.strftime("%Y%m%d-%H%M%S")
            dest = self.root / self.BACKUP / self._stamp / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dest)
        pre.remove(path)
        self._dirty = True

    def put(self, path: str, data: bytes) -> None:
        self._check(path)
        self._protect(path, data)
        super().put(path, data)

    def delete(self, path: str) -> None:
        self._check(path)
        self._protect(path, None)
        super().delete(path)

    def put_if(self, path: str, data: bytes, expect: bytes | None) -> bool:
        self._check(path)
        self._protect(path, data)
        ok = super().put_if(path, data, expect)
        self.finish()
        return ok

    def finish(self):
        if self._dirty:
            self._write_mark()


class GitTarget(DirTarget):
    """A directory inside a git working tree (e.g. a GitHub Pages repo);
    `finish()` commits (and optionally pushes) if anything changed."""

    def __init__(self, path, name=None, message="coulomb publish", push: bool = False):
        super().__init__(path, name or f"git:{Path(path).resolve()}")
        self.message, self.push = message, push

    put_if = None  # the push is the compare-and-swap: a rejected push raises PushRejected

    def finish(self):
        """Commit; with push=True, push. A rejected push (someone else pushed
        first) resets the working tree to the remote and raises PushRejected:
        the round lost, and the next one re-sends from the confirmed cursor."""
        if not (self.writes or self.deletes):
            return False
        git = ["git", "-C", str(self.root)]
        subprocess.run([*git, "add", "-A", "."], check=True, capture_output=True)
        r = subprocess.run([*git, "commit", "-q", "-m", self.message], capture_output=True)
        if r.returncode != 0 and b"nothing to commit" not in r.stdout + r.stderr:
            raise IOError(r.stderr.decode() or r.stdout.decode())
        self.writes, self.deletes = [], []
        if self.push:
            r = subprocess.run([*git, "push", "-q"], capture_output=True)
            if r.returncode != 0:
                subprocess.run([*git, "fetch", "-q"], check=True, capture_output=True)
                subprocess.run([*git, "reset", "-q", "--hard", "@{u}"], check=True, capture_output=True)
                raise PushRejected(r.stderr.decode().strip())
        return True


def sigv4_headers(method: str, url: str, headers: dict, payload_hash: str, region: str, service: str,
                  access_key: str, secret_key: str, amz_date: str) -> dict:
    """AWS Signature Version 4 (header form). Signs host, x-amz-* and the given
    headers. Returns headers including Authorization."""
    u = urllib.parse.urlsplit(url)
    hdrs = {k.lower(): str(v).strip() for k, v in headers.items()}
    hdrs["host"] = u.netloc
    hdrs["x-amz-date"] = amz_date
    hdrs["x-amz-content-sha256"] = payload_hash
    signed = sorted(hdrs)
    canonical_uri = urllib.parse.quote(u.path or "/", safe="/~")
    q = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
    canonical_query = "&".join(
        f"{urllib.parse.quote(k, safe='~')}={urllib.parse.quote(v, safe='~')}" for k, v in sorted(q))
    canonical = "\n".join([
        method, canonical_uri, canonical_query,
        "".join(f"{h}:{hdrs[h]}\n" for h in signed), ";".join(signed), payload_hash,
    ])
    date = amz_date[:8]
    scope = f"{date}/{region}/{service}/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical.encode()).hexdigest()])
    k = ("AWS4" + secret_key).encode()
    for part in (date, region, service, "aws4_request"):
        k = hmac.new(k, part.encode(), hashlib.sha256).digest()
    sig = hmac.new(k, to_sign.encode(), hashlib.sha256).hexdigest()
    hdrs["authorization"] = (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
                             f"SignedHeaders={';'.join(signed)}, Signature={sig}")
    return hdrs


class _Pool:
    """Connections to one host kept open and reused (a bucket: no new connection, nor TLS
    handshake, per object). One idle past `IDLE_S` isn't reused (servers close them: B2, S3);
    one found closed anyway is retried once on a new connection, and the rest idle with it
    are dropped (closed alike, most likely)."""

    MAX_IDLE = 16
    IDLE_S = 15.0

    def __init__(self, scheme: str, netloc: str):
        import threading

        self.scheme, self.netloc = scheme, netloc
        self.idle: list = []  # [(connection, when it went idle: monotonic)]
        self.lock = threading.Lock()

    def _take(self):
        """An idle connection fresh enough to reuse, else None (the stale ones closed)."""
        import time

        now, stale, got = time.monotonic(), [], None
        with self.lock:
            while self.idle:
                conn, since = self.idle.pop()
                if now - since <= self.IDLE_S:
                    got = conn
                    break
                stale.append(conn)
        for c in stale:
            c.close()
        return got

    def _drop_idle(self):
        with self.lock:
            idle, self.idle = self.idle, []
        for c, _ in idle:
            c.close()

    def _new(self, timeout: float):
        import http.client

        if self.scheme == "https":
            import ssl

            return http.client.HTTPSConnection(self.netloc, timeout=timeout, context=ssl.create_default_context())
        return http.client.HTTPConnection(self.netloc, timeout=timeout)

    def request(self, method: str, target: str, headers: dict, body: bytes | None,
                timeout: float) -> tuple[int, bytes]:
        import http.client
        import time

        for attempt in (0, 1):
            conn = self._take() if attempt == 0 else None  # (a retry: always a new connection)
            reused = conn is not None
            if conn is None:
                conn = self._new(timeout)
            conn.timeout = timeout
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
            try:
                conn.request(method, target, body=body, headers=headers)
                r = conn.getresponse()
                data = r.read(RESPONSE_MAX + 1)
            except (http.client.RemoteDisconnected, ConnectionResetError, BrokenPipeError) as e:
                conn.close()
                if reused and attempt == 0:
                    self._drop_idle()  # (closed by the other end while idle: once more, on a new one)
                    continue
                raise FetchError(f"{method} {self.scheme}://{self.netloc}{target}: {e}") from e
            except (OSError, http.client.HTTPException) as e:
                conn.close()
                raise FetchError(f"{method} {self.scheme}://{self.netloc}{target}: {e}") from e
            if len(data) > RESPONSE_MAX:
                conn.close()
                raise FetchError(f"{target}: response too large")
            if r.will_close:
                conn.close()
            else:
                with self.lock:
                    if len(self.idle) < self.MAX_IDLE:
                        self.idle.append((conn, time.monotonic()))
                        conn = None
                if conn is not None:
                    conn.close()
            return r.status, data
        raise FetchError(f"{method} {target}: no connection")  # pragma: no cover


_POOLS: dict[tuple[str, str], _Pool] = {}


def pooled_request(method: str, url: str, headers: dict, body: bytes | None, timeout: float) -> tuple[int, bytes]:
    """`http_request` over a kept-open connection to the URL's host (for one we talk to
    all the time: a bucket). No redirects."""
    import sys

    if sys.platform == "emscripten":
        return http_request(method, url, headers, body, timeout)
    u = urllib.parse.urlsplit(url)
    pool = _POOLS.get((u.scheme, u.netloc))
    if pool is None:
        pool = _POOLS.setdefault((u.scheme, u.netloc), _Pool(u.scheme, u.netloc))
    return pool.request(method, (u.path or "/") + (f"?{u.query}" if u.query else ""), headers, body, timeout)


DELETE_MANY = 1000  # (keys in one DeleteObjects request: S3's limit)


class S3Target:
    """S3-compatible object storage (AWS S3, Cloudflare R2, B2, MinIO, ...), path-style
    URLs: {endpoint}/{bucket}/{prefix}{path}. Sets Cache-Control per path class. Requests
    go over kept-open connections, and are timed (`coulomb.metrics`: "bucket")."""

    def __init__(self, endpoint: str, bucket: str, access_key: str, secret_key: str, region: str = "us-east-1",
                 prefix: str = "", name: str | None = None, timeout: float = 60, clock=None):
        self.endpoint, self.bucket, self.prefix = endpoint.rstrip("/"), bucket, prefix
        self.ak, self.sk, self.region, self.timeout = access_key, secret_key, region, timeout
        self.name = name or f"s3:{self.endpoint}/{bucket}/{prefix}"
        self.clock = clock or (lambda: datetime.datetime.now(datetime.timezone.utc))
        self.writes: list[str] = []
        self.edge = False  # (a purging CDN reads it: see layout.cache_control)
        self.flat = True  # (keys, not folders: "a/b" and "a/b/index.html" both, and no index pages)
        self.deletes: list[str] = []

    def _request(self, method: str, path: str, data: bytes = b"", extra: dict | None = None,
                 conditional: dict | None = None) -> bool:
        from . import layout

        url = f"{self.endpoint}/{self.bucket}/{self.prefix}{urllib.parse.quote(path, safe='/')}"
        amz_date = self.clock().strftime("%Y%m%dT%H%M%SZ")
        headers = sigv4_headers(method, url, extra or {}, hashlib.sha256(data).hexdigest(), self.region, "s3",
                                self.ak, self.sk, amz_date)
        headers.pop("host")
        if method == "PUT":
            headers["cache-control"] = layout.cache_control(path, self.edge)  # unsigned: proxies may rewrite
        headers.update(conditional or {})
        status, out = self._send(method, url, headers, data if method == "PUT" else None, len(data))
        if status < 300 or (method == "DELETE" and status == 404):
            return True
        if conditional and status in (409, 412):
            return False  # precondition failed: someone else wrote first
        raise HttpError(f"{method} {url}: HTTP {status} {out[:200]!r}", status)

    def put(self, path: str, data: bytes, content_type: str | None = None) -> None:
        from . import layout

        self._request("PUT", path, data, {"content-type": content_type or layout.content_type(path)})
        self.writes.append(path)

    def get(self, path: str) -> bytes | None:
        """The object's bytes, or None when there's none."""
        url = f"{self.endpoint}/{self.bucket}/{self.prefix}{urllib.parse.quote(path, safe='/')}"
        headers = sigv4_headers("GET", url, {}, hashlib.sha256(b"").hexdigest(), self.region, "s3", self.ak, self.sk,
                                self.clock().strftime("%Y%m%dT%H%M%SZ"))
        headers.pop("host")
        status, out = self._send("GET", url, headers, None, 0)
        if status == 404:
            return None
        if status >= 300:
            raise HttpError(f"GET {url}: HTTP {status} {out[:200]!r}", status)
        return out

    def _send(self, method: str, url: str, headers: dict, body: bytes | None, n: int) -> tuple[int, bytes]:
        from . import metrics

        with metrics.timed("bucket", op=method):
            status, out = pooled_request(method, url, headers, body, self.timeout)
        metrics.count("bucket.requests", op=method, status=status // 100 * 100)
        metrics.count("bucket.bytes", n if method in ("PUT", "POST") else len(out), op=method)
        return status, out

    def delete_many(self, paths: list[str]) -> None:
        """Delete several objects, up to DELETE_MANY in a request (S3's DeleteObjects)."""
        import base64
        from xml.sax.saxutils import escape

        for i in range(0, len(paths), DELETE_MANY):
            part = paths[i:i + DELETE_MANY]
            body = ("<Delete><Quiet>true</Quiet>" + "".join(
                f"<Object><Key>{escape(self.prefix + p)}</Key></Object>" for p in part) + "</Delete>").encode()
            url = f"{self.endpoint}/{self.bucket}?delete"
            extra = {"content-md5": base64.b64encode(hashlib.md5(body).digest()).decode(),
                     "content-type": "application/xml"}
            headers = sigv4_headers("POST", url, extra, hashlib.sha256(body).hexdigest(), self.region, "s3",
                                    self.ak, self.sk, self.clock().strftime("%Y%m%dT%H%M%SZ"))
            headers.pop("host")
            status, out = self._send("POST", url, headers, body, len(body))
            if status >= 300:
                raise HttpError(f"POST {url} (delete {len(part)}): HTTP {status} {out[:200]!r}", status)
            if b"<Error>" in out and b"NoSuchKey" not in out:
                raise HttpError(f"POST {url} (delete {len(part)}): {out[:300]!r}", 500)
            self.deletes += part

    def under(self, sub: str) -> S3Target:
        """The same bucket, below `sub` (e.g. one site's folder)."""
        t = S3Target(self.endpoint, self.bucket, self.ak, self.sk, self.region, self.prefix + sub,
                     timeout=self.timeout, clock=self.clock)
        t.edge = self.edge
        return t

    def delete(self, path: str) -> None:
        self._request("DELETE", path)
        self.deletes.append(path)

    def put_if(self, path: str, data: bytes, expect: bytes | None) -> bool:
        """Conditional write (S3/R2 conditional writes): If-Match the ETag of
        `expect` (MD5 of the bytes for a single-part PUT), or If-None-Match: *
        when the path should be absent."""
        from . import layout

        cond = {"if-none-match": "*"} if expect is None else {"if-match": f'"{hashlib.md5(expect).hexdigest()}"'}
        ok = self._request("PUT", path, data, {"content-type": layout.content_type(path)}, conditional=cond)
        if ok:
            self.writes.append(path)
        return ok


PROGRESS = None  # (done, total) -> None: a commit's files sent (GitHubTarget), for a page to show
_WROTE: dict[tuple[str, str, str], str] = {}  # (api, repo, branch) -> the commit this process last put there
_ASKED = itertools.count()


class GitHubTarget:
    """A branch of a GitHub repository (e.g. the GitHub Pages branch), written
    through the REST API -- no `git` binary, so it works on phones and in a
    browser (the API sends CORS headers).

    `one_commit`: a publish round's files go in one commit (each is a Pages build), and its
    confirmed deletions in the next round's (coulomb.repo.push_round) -- a round of their own
    if none comes within `deletes_wait` seconds: (pages, files, e.g. a deleted post's page, that
    don't stay up), else (internal files nobody links to: superseded objects).

    Puts and deletes are staged; one commit carries them (blobs, a tree on the
    previous tree, a commit, a fast-forward ref update). `put_if` makes the
    view head a true compare-and-swap: it reads the path at the branch tip
    and commits only if it still holds `expect`; if the tip moved for another
    reason (another device's content), the commit is rebased onto it and
    retried. `read` reads at the exact tip commit, never through the CDN.

    `request(method, api_path, json_body) -> (status, parsed json | bytes)`
    is injectable (tests use an in-memory fake)."""

    one_commit = True
    deletes_wait = (60.0, 3600.0)

    API = "https://api.github.com"

    def __init__(self, repo: str, branch: str = "gh-pages", token: str | None = None, prefix: str = "",
                 name: str | None = None, message: str = "coulomb publish", request=None, timeout: float = 60,
                 api: str | None = None):
        self.repo, self.branch, self.token = repo, branch, token
        self.api = (api or self.API).rstrip("/")  # GitHub Enterprise, or a local stand-in
        self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        self.name = name or f"github:{repo}@{branch}/{self.prefix}"
        self.message, self.timeout = message, timeout
        self._request = request or self._http
        self.pending: dict[str, bytes | None] = {}
        self.writes: list[str] = []
        self.deletes: list[str] = []
        self.commits = 0

    # --- HTTP ---------------------------------------------------------------------------

    def _http(self, method: str, path: str, body=None):
        import json

        raw = path.startswith("raw:")
        url = self.api + (path[4:] if raw else path)
        headers = {"Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "coulomb"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        status, out = http_request(method, url, headers, data, self.timeout)
        if raw and status == 200:
            return status, out
        try:
            return status, json.loads(out or b"null")
        except ValueError:
            return status, out

    def _call(self, method: str, path: str, body=None, ok=(200, 201)):
        status, out = self._request(method, path, body)
        if status not in ok:
            raise HttpError(f"GitHub {method} {path}: HTTP {status} {str(out)[:200]}", status)
        return status, out

    # --- git objects ------------------------------------------------------------------------

    def _tip(self) -> str | None:
        """The branch's commit sha (None: the branch doesn't exist yet). Asked anew each time (the
        API's answers may be cached for a minute, and a browser's cache would keep an old one)."""
        status, out = self._call("GET", f"/repos/{self.repo}/git/ref/heads/{self.branch}?_={next(_ASKED)}",
                                 ok=(200, 404))
        return out["object"]["sha"] if status == 200 else None

    def _read_at(self, sha: str | None, path: str) -> bytes | None:
        if sha is None:
            return None
        # The contents API only names the file's blob: what it returns of a file it takes for text
        # (one mostly of ASCII bytes) it re-encodes to UTF-8, base64 or raw alike -- a Windows-1252
        # guess, so 0x86 comes back as U+2020. The blobs API gives the bytes as stored.
        q = urllib.parse.quote(self.prefix + path, safe="/")
        status, out = self._call("GET", f"/repos/{self.repo}/contents/{q}?ref={sha}", ok=(200, 404))
        if status != 200 or not isinstance(out, dict) or out.get("type") != "file":
            return None
        _, data = self._call("GET", f"raw:/repos/{self.repo}/git/blobs/{out['sha']}")
        return data if isinstance(data, bytes) else None

    def _commit(self, changes: dict[str, bytes | None], parent: str | None) -> bool:
        """Commit `changes` on `parent`; False if the branch moved (not a fast-forward)."""
        import base64

        entries = []
        for i, (path, data) in enumerate(sorted(changes.items())):
            if PROGRESS is not None:
                PROGRESS(i, len(changes))
            full = self.prefix + path
            if data is None:
                # deleting a path the tree doesn't have is refused by the API: check first
                if parent is not None and self._read_at(parent, path) is not None:
                    entries.append({"path": full, "mode": "100644", "type": "blob", "sha": None})
                continue
            try:
                entries.append({"path": full, "mode": "100644", "type": "blob", "content": data.decode("utf-8")})
            except UnicodeDecodeError:
                _, b = self._call("POST", f"/repos/{self.repo}/git/blobs",
                                  {"content": base64.b64encode(data).decode(), "encoding": "base64"})
                entries.append({"path": full, "mode": "100644", "type": "blob", "sha": b["sha"]})
        tree: dict = {"tree": entries}
        if parent is not None:
            _, c = self._call("GET", f"/repos/{self.repo}/git/commits/{parent}")
            tree["base_tree"] = c["tree"]["sha"]
            if not entries:
                return True  # (nothing changes: no commit)
        _, t = self._call("POST", f"/repos/{self.repo}/git/trees", tree)
        if parent is not None and t["sha"] == tree["base_tree"]:
            return True  # (the same files: no commit, no Pages build)
        _, c = self._call("POST", f"/repos/{self.repo}/git/commits",
                          {"message": self.message, "tree": t["sha"], "parents": [parent] if parent else []})
        if parent is None:
            status, _ = self._call("POST", f"/repos/{self.repo}/git/refs",
                                   {"ref": f"refs/heads/{self.branch}", "sha": c["sha"]}, ok=(201, 422))
        else:
            status, out = self._call("PATCH", f"/repos/{self.repo}/git/refs/heads/{self.branch}",
                                     {"sha": c["sha"], "force": False}, ok=(200, 409, 422))
            self.refused = out.get("message") if isinstance(out, dict) else None
        if status in (200, 201):
            self.commits += 1
            _WROTE[(self.api, self.repo, self.branch)] = c["sha"]
            return True
        return False

    # --- Target -------------------------------------------------------------------------------

    def put(self, path: str, data: bytes) -> None:
        self.pending[path] = data
        self.writes.append(path)

    def delete(self, path: str) -> None:
        self.pending[path] = None
        self.deletes.append(path)

    def read(self, path: str) -> bytes | None:
        return self._read_at(self._tip(), path)

    def finish(self, attempts: int = 8) -> bool:
        """Commit what's staged. Staged files are content-addressed or
        last-writer-wins pages, so a moved branch is simply rebased onto."""
        if not self.pending:
            return False
        tried: set = set()
        for _ in range(attempts):
            tip, mine = self._tip(), _WROTE.get((self.api, self.repo, self.branch))
            # (refused on the branch's tip as read, read again the same: GitHub hasn't caught up with
            # a commit of ours yet, so on that)
            parent = mine if tip in tried and mine is not None and mine not in tried else tip
            tried.add(parent)
            if self._commit(self.pending, parent):
                self.pending = {}
                return True
        raise PushRejected(f"branch kept moving ({getattr(self, 'refused', None) or 'refused'})")

    def names(self) -> list[str]:
        """The branch's top-level paths (under the prefix), at its tip: [] if there's no branch."""
        tip = self._tip()
        if tip is None:
            return []
        _, c = self._call("GET", f"/repos/{self.repo}/git/commits/{tip}")
        _, t = self._call("GET", f"/repos/{self.repo}/git/trees/{c['tree']['sha']}")
        return [e["path"][len(self.prefix):] for e in (t or {}).get("tree") or [] if e["path"].startswith(self.prefix)]

    def drop(self, paths: list[str]) -> None:
        """Remove `paths` from the branch, and the branch itself once nothing else is on it (a
        branch of short-lived files: the pairing mailbox). Top-level paths."""
        tip = self._tip()
        if tip is None:
            return
        _, c = self._call("GET", f"/repos/{self.repo}/git/commits/{tip}")
        _, t = self._call("GET", f"/repos/{self.repo}/git/trees/{c['tree']['sha']}")
        names = {e["path"] for e in (t or {}).get("tree") or []}
        mine = {self.prefix + p for p in paths}
        if names <= mine:  # (nothing else: the branch goes, rather than a commit of an empty tree)
            self._call("DELETE", f"/repos/{self.repo}/git/refs/heads/{self.branch}", ok=(200, 204, 404, 422))
        elif names & mine:
            for p in paths:
                self.delete(p)
            self.finish()

    def put_if(self, path: str, data: bytes, expect: bytes | None, attempts: int = 8) -> bool:
        """Commit everything staged plus `path` iff `path` still holds `expect`."""
        for _ in range(attempts):
            tip = self._tip()
            if self._read_at(tip, path) != expect:
                self.finish()  # the round lost; what it staged is harmless (content-addressed, pages)
                return False
            if self._commit({**self.pending, path: data}, tip):
                self.pending = {}
                self.writes.append(path)
                return True
        raise PushRejected("branch kept moving")


def file_digest(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def make_target(out: str | None, git: bool = False, push: bool = False, s3: str | None = None, prefix: str = "",
                github: str | None = None):
    """Publish target from CLI-style options: a directory, a git working tree
    (commit, optionally push), `s3="https://endpoint/bucket"` with
    credentials in COULOMB_S3_ACCESS_KEY / COULOMB_S3_SECRET_KEY (/ _REGION),
    or `github="owner/repo[@branch]"` with a token in COULOMB_GITHUB_TOKEN
    (contents: read and write)."""
    import os

    if github:
        repo, _, branch = github.partition("@")
        token = os.environ.get("COULOMB_GITHUB_TOKEN")
        if repo.count("/") != 1 or not token:
            raise ValueError("github target: OWNER/REPO[@BRANCH] with COULOMB_GITHUB_TOKEN set")
        return GitHubTarget(repo, branch or "gh-pages", token, prefix=prefix)
    if s3:
        endpoint, _, bucket = s3.rstrip("/").rpartition("/")
        ak, sk = os.environ.get("COULOMB_S3_ACCESS_KEY"), os.environ.get("COULOMB_S3_SECRET_KEY")
        if not (endpoint and bucket and ak and sk):
            raise ValueError("s3 target: ENDPOINT/BUCKET with COULOMB_S3_ACCESS_KEY / COULOMB_S3_SECRET_KEY set")
        return S3Target(endpoint, bucket, ak, sk, region=os.environ.get("COULOMB_S3_REGION", "us-east-1"),
                        prefix=prefix)
    if not out:
        raise ValueError("give an output directory, or an s3 target")
    return GitTarget(out, push=push) if git else DirTarget(out)
