"""Reaching other servers from this one: its own roles in-process (no
round trip out through a proxy and back), others over HTTP, and only where
`reachable` allows (what anyone it serves, or anyone it aggregates, can make
it fetch)."""

from __future__ import annotations

import functools
import time
import urllib.parse

from .serve import respond, respond_sites
from .services import HttpNet
from .transport import FetchError, HttpFetcher


def reachable(public: str):
    """Which addresses the server may reach for its web accounts (`allow` for
    the HTTP client): what anyone signed up can make it fetch. https; plain
    http only on a private network; private networks (a LAN, Tailscale)
    only from a server on one; this machine and link-local addresses (cloud
    metadata) only from a server on this machine. Never file:."""
    here = _where(urllib.parse.urlsplit(public).hostname or "")

    def allow(url: str) -> bool:
        u = urllib.parse.urlsplit(url)
        if u.scheme not in ("https", "http") or not u.hostname:
            return False
        there = _where(u.hostname)
        if u.scheme == "http" and there == "public":
            return False
        return there == "public" or there == "private" and here != "public" or here == "local"

    return allow


@functools.lru_cache(maxsize=512)
def _where_cached(host: str, minute: int) -> str:
    import ipaddress
    import socket

    if host == "localhost" or host.endswith(".localhost"):
        return "local"
    if host.endswith(".ts.net"):
        return "private"
    try:
        ips = [ipaddress.ip_address(host.strip("[]"))]
    except ValueError:
        try:
            ips = [ipaddress.ip_address(a[4][0].split("%")[0]) for a in socket.getaddrinfo(host, None)]
        except (OSError, UnicodeError, ValueError):
            return "public"  # (it won't connect either)
    ranks = {"local": 2, "private": 1, "public": 0}
    worst = "public"
    for ip in ips:
        ip = getattr(ip, "ipv4_mapped", None) or ip
        kind = "local" if ip.is_loopback or ip.is_link_local or ip.is_unspecified else \
            "private" if ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10") else "public"
        worst = max(worst, kind, key=ranks.__getitem__)
    return worst


def _where(host: str) -> str:
    """"local" (this machine, link-local), "private" (a LAN, Tailscale) or
    "public"; for a name, the most inward address it resolves to."""
    return _where_cached(host.lower(), int(time.time() // 60))


class LoopNet:
    """Service calls: this server's own roles in-process, others over HTTP."""

    def __init__(self, roles, public: str):
        self.roles, self.public, self.http = roles, public, HttpNet(allow=reachable(public))

    def __call__(self, url: str, body: bytes) -> bytes:
        if url.startswith(self.public):
            status, _, out = respond(self.roles, "POST", "/" + url[len(self.public):], body)
            if status != 200:
                raise FetchError(f"{url}: HTTP {status}")
            return out
        return self.http(url, body)


class LoopFetcher:
    """Reading sites: this server's own in-process, others over HTTP."""

    def __init__(self, roles, public: str):
        self.roles, self.public, self.http = roles, public, HttpFetcher(allow=reachable(public))
        self.log: list[str] = []  # (kept empty: a long-running server)

    def here(self, url: str) -> bool:
        """Whether `url` is one of this server's own sites (read in-process: no copy's needed)."""
        host = self.roles.get("/host")
        return host is not None and (url.startswith((host.sites_url, self.public + "s/")))

    def get(self, url: str, mutable: bool = False) -> bytes | None:
        host = self.roles.get("/host")
        if host is not None and host.separate and url.startswith(host.sites_url):
            status, _, out = respond_sites(self.roles, "GET", "/" + url[len(host.sites_url):].split("?")[0])
            return out if status == 200 else None
        if url.startswith(self.public):
            rest = url[len(self.public):]
            keep = rest.startswith(("wm/", ".well-known/coulomb-handle"))  # (these read their query; sites' files don't)
            status, _, out = respond(self.roles, "GET", "/" + (rest if keep else rest.split("?")[0]))
            return out if status == 200 else None
        out = self.http.get(url, mutable)
        self.http.log.clear()
        return out
