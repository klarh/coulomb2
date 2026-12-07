"""Purging a CDN in front of the content host (design C.L.3, item 7).

With a purger, what the host serves stays at the edge until it changes
(`layout.cache_control(path, edge=True)`: `s-maxage` for shared caches only,
so browsers still revalidate against the edge), and the host purges exactly
the paths each write batch changed, and what moderation withholds. Heads are
the exception: readers poll them, so they're kept at the edge for a few
seconds only (readers' fetches share 5-second windows, see `transport`).

    cloudflare:ZONE_ID   token in COULOMB_CDN_TOKEN (Zone > Cache Purge)
    bunny                key in COULOMB_CDN_TOKEN (the account API key)

A purge that fails is logged and dropped: the write it follows stands, and the
edge serves the old copy until the next purge of that path or its expiry.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import urllib.parse
from collections.abc import Callable, Iterable

from .transport import FetchError, http_request

BATCH = 30  # URLs per Cloudflare call (its smallest plan's limit)
QUEUE_MAX = 10_000  # URLs waiting at most; beyond that a whole-site purge is cheaper


class PurgeError(RuntimeError):
    pass


def _post(url: str, headers: dict, body: dict | None, request=http_request) -> None:
    data = json.dumps(body).encode() if body is not None else b""
    status, out = request("POST", url, {**headers, "Content-Type": "application/json"}, data, 15)
    if status >= 300:
        raise PurgeError(f"{url.split('?')[0]}: HTTP {status} {out[:200]!r}")


class Cloudflare:
    """Purge by URL (30 a call) and by prefix (no scheme: "host/path/")."""

    def __init__(self, zone: str, token: str, request=http_request):
        self.url = f"https://api.cloudflare.com/client/v4/zones/{zone}/purge_cache"
        self.headers = {"Authorization": f"Bearer {token}"}
        self.request = request

    def purge(self, urls: list[str]) -> None:
        for i in range(0, len(urls), BATCH):
            _post(self.url, self.headers, {"files": urls[i:i + BATCH]}, self.request)

    def purge_prefix(self, url: str) -> None:
        _post(self.url, self.headers, {"prefixes": [url.split("://", 1)[-1]]}, self.request)


class Bunny:
    """Purge by URL, one a call; a prefix is a URL ending in "*"."""

    API = "https://api.bunny.net/purge"

    def __init__(self, key: str, request=http_request):
        self.headers = {"AccessKey": key}
        self.request = request

    def purge(self, urls: list[str]) -> None:
        for u in urls:
            _post(f"{self.API}?url={urllib.parse.quote(u, safe='')}&async=true", self.headers, None, self.request)

    def purge_prefix(self, url: str) -> None:
        self.purge([url.rstrip("*") + "*"])


def from_spec(spec: str, token: str | None = None, request=http_request):
    """A purger from "cloudflare:ZONE" or "bunny" (the token from COULOMB_CDN_TOKEN)."""
    kind, _, arg = spec.partition(":")
    token = token or os.environ.get("COULOMB_CDN_TOKEN", "")
    if not token:
        raise ValueError("a CDN purger needs its API token in COULOMB_CDN_TOKEN")
    if kind == "cloudflare" and arg:
        return Cloudflare(arg, token, request)
    if kind == "bunny" and not arg:
        return Bunny(token, request)
    raise ValueError(f"unknown CDN {spec!r}: cloudflare:ZONE_ID or bunny")


class Purges:
    """URLs to purge, sent off the request path: by a thread that wakes when there's
    work (`background`), or at once (a function instance, whose threads stop with
    the response). Repeats coalesce; too many waiting becomes a purge of each site."""

    def __init__(self, purger, background: bool = True, log: Callable[[str], None] | None = None):
        self.purger = purger
        self.log = log or (lambda m: print(f"cdn: {m}", file=sys.stderr, flush=True))
        self.background = background
        self._urls: dict[str, None] = {}
        self._prefixes: dict[str, None] = {}
        self._cv = threading.Condition()
        self._busy = False
        self._thread = None

    def urls(self, urls: Iterable[str]) -> None:
        self._add(urls, ())

    def prefix(self, url: str) -> None:
        self._add((), (url,))

    def _add(self, urls, prefixes) -> None:
        with self._cv:
            self._urls.update(dict.fromkeys(urls))
            self._prefixes.update(dict.fromkeys(prefixes))
            if len(self._urls) > QUEUE_MAX:  # (each site's prefix instead: the URL's first path segment)
                for u in self._urls:
                    scheme, _, rest = u.partition("://")
                    host, _, path = rest.partition("/")
                    self._prefixes[f"{scheme}://{host}/{path.split('/', 1)[0]}/"] = None
                self._urls.clear()
            if not self.background:
                pass
            elif self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="cdn-purge", daemon=True)
                self._thread.start()
            else:
                self._cv.notify()
        if not self.background:
            self.flush()

    def _take(self) -> tuple[list[str], list[str]]:
        urls, prefixes = list(self._urls), list(self._prefixes)
        self._urls.clear()
        self._prefixes.clear()
        return urls, prefixes

    def _send(self, urls: list[str], prefixes: list[str]) -> None:
        try:
            for p in prefixes:
                self.purger.purge_prefix(p)
            covered = [u for u in urls if not any(u.startswith(p) for p in prefixes)]
            if covered:
                self.purger.purge(covered)
        except (PurgeError, FetchError, OSError) as e:
            self.log(f"purge failed ({len(urls)} URLs, {len(prefixes)} prefixes): {e}")

    def _run(self) -> None:
        while True:
            with self._cv:
                while not (self._urls or self._prefixes):
                    self._busy = False
                    self._cv.notify_all()
                    if not self._cv.wait(timeout=60):
                        self._thread = None
                        return
                self._busy = True
                urls, prefixes = self._take()
            self._send(urls, prefixes)

    def flush(self) -> None:
        """Send what's waiting now (or wait for the thread to have sent it)."""
        with self._cv:
            if self.background and self._thread is not None and self._thread.is_alive():
                self._cv.wait_for(lambda: not (self._urls or self._prefixes) and not self._busy, timeout=30)
                return
            urls, prefixes = self._take()
        if urls or prefixes:
            self._send(urls, prefixes)
