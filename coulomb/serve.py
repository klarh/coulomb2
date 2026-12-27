"""One program for the live services, with chosen roles (design C.L.2).

    coulomb-serve --dev ./scratch --invite alice --invite bob   # everything, in one folder
    coulomb-serve invite carol --dev ./scratch                  # another friend, while it runs
    coulomb-serve sites --dev ./scratch                         # who has a site
    coulomb-serve --roles push,witness                          # keeps nothing lasting
    coulomb-serve --roles inbox,prekeys,sequencer \\
        --store sqlite:///srv/coulomb.db --open                  # one small server
    coulomb-serve --roles all --store postgres://… --open        # several processes, one database

Each role answers at its own path: POST /inbox, /prekeys, /sequencer,
/witness, /push, /host; the content host also serves sites at GET
/s/<name>/. An identity lists, e.g., {"kind": "inbox", "url":
"https://svc.example/inbox/", "key": …}. All roles sign with the server's one
key. Inbox and prekeys serve many identities: with --open, any identity
whose authority lists the service enrolls itself (its devices do it on
first use); --tenant ID=URL adds one by hand. Without --open, only those
are served, and those with a site on this server's content host (its
invites list its inbox and prekeys). The content host takes identities by
invite.

--dev DIR is a self-contained server for trying things out with friends:
every role, open enrollment, its key and its store (SQLite) in DIR. Delete
DIR to start over (everyone's sites and accounts go with it). Invites print
as one line a friend pastes into the app; they set up the site and the
inbox, prekeys, sequencer and push service in one go. --public-url is the
address friends reach the server at (default http://HOST:PORT/); plain
http is accepted for localhost and private-network addresses only (a LAN,
Tailscale); anything else needs TLS (--tls-cert/--tls-key, or a proxy).

Everything here is optional: an identity on static hosting alone has
messages, groups and everything else (C.L). The services add guarantees
and speed. `wsgi_app(roles)` serves the same roles from any WSGI host.

--web (part of --dev) adds a browser front end at /app/ for trying it out
with no app: accounts sign up (with an invite, or none with
--open-signup), post with images, reply, repost, follow, message and add
an app as another device; each is an identity whose device lives on the
server (coulomb_app/hosted.py). Signed-in accounts sync in the
background; sign-ins are remembered across restarts (--web-remember-days).
--web-apps chooses its parts: social (posts, sites, Everyone), chat
(messages) and gallery (picture posts, with their own pages at each
site's gallery/); all three by default. A server without "gallery" shows
no Gallery tab, and its accounts' sites have no gallery pages.

--config FILE reads the same settings from a TOML file (flags given on the
command line win; relative paths are from the file's folder):

    public_url = "https://box.example.ts.net/"
    listen = "127.0.0.1:8080"
    store = "sqlite:///state.db"
    key = "service.key"
    open = true                 # any identity listing a service here may enroll
    tenants = ["c1i…=https://…/"]
    owners = ["c1i…"]           # every moderation power here (--owner)
    trust_proxy = true          # behind a reverse proxy (--trust-proxy)
    workers = 4                 # processes behind a router (--workers)

    [roles]                     # what runs here (the rest doesn't)
    host = true
    inbox = true
    prekeys = true
    sequencer = true
    push = false
    witness = false
    heads = false               # aggregation (C.A): heads, query, cache; with [aggregate]

    [host]
    open_signup = false
    quota_mb = 1024
    signups_hour = 100          # open sign-ups an hour (0: no bound)
    signups_source_day = 3      # open sign-ups a day from one address
    budget_mb = 0               # open sign-up closes once the sites keep this much together (0: no budget)

    [web]
    enabled = true
    dir = "web"
    remember_days = 30
    apps = ["social", "chat", "gallery"]

    [tls]
    cert = "cert.pem"
    key = "key.pem"

    [sites]                     # sites from an address of their own
    url = "https://sites.example.ts.net/"
    listen = "127.0.0.1:8081"

    [aggregate]                 # the aggregation roles' (--trust, --block, --search...)
    trust_local = true
    trust_seed = ["c1i…=https://…/"]
    labelers = ["c1i…=https://…/"]
    search = true

Every flag that changes what a running server does has a setting (CONFIG lists
them: mostly the flag without its table's prefix, `--web-public` is `[web] public`).
`coulomb-serve --check-config --config FILE` checks a file.

GET /.well-known/coulomb.json says what a server offers: its address and
key, each role's URL, whether it enrolls anyone and takes sign-ups, and
the web front end's address.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import sys
import tempfile
import threading
import time
import urllib.parse
from http import HTTPStatus
from pathlib import Path

from .crypto import SigningKey
from .host import INVITE_TTL_MS, Host, invite_link
from .kv import KV, open_kv
from .services import (
    IdentityService,
    Inbox,
    LogService,
    Prekeys,
    Push,
    Sequencer,
    Service,
    Witness,
    now_ms,
)

ROLES = ("inbox", "prekeys", "sequencer", "witness", "push", "host", "release", "webmention")
AGG_ROLES = ("heads", "query", "cache")  # aggregation (C.A): only when named, with a trusted set
CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type", "Access-Control-Max-Age": "86400"}
STATUS = {200: "200 OK", 204: "204 No Content", 301: "301 Moved Permanently", 303: "303 See Other", 400: "400 Bad Request", 403: "403 Forbidden", 404: "404 Not Found",
          405: "405 Method Not Allowed", 413: "413 Payload Too Large", 500: "500 Internal Server Error"}


def make_roles(key: SigningKey, kv: KV, fetcher, roles=ROLES, tenants=(), open: bool = False,
               clock=now_ms, net=None, public_url: str = "http://localhost:8080/", agg=None, platforms=(),
               owners=(), **host) -> dict[str, Service]:
    """{path: service} for the chosen roles, sharing one store and key.
    `agg`: the aggregate.Aggregator the aggregation roles share.
    `platforms`: platform push senders besides Web Push (APNs, FCM).
    `owners`: identities with every moderation power (`moderation_of`).
    `host`: Host options (quota, open_signup)."""
    from .kv import MemoryKV
    from .moderation import Moderation

    out: dict[str, Service] = {}
    kv = kv if kv is not None else MemoryKV(clock)  # (one store the roles share, in memory by default)
    mod = Moderation(key, kv, clock, owners)
    if agg is None and any(r in AGG_ROLES for r in roles):
        raise ValueError("the aggregation roles need a trusted set (--trust, --trust-seed or --trust-list)")
    for r in roles:
        if r == "inbox":
            out["/inbox"] = Inbox(key, fetcher, kv, clock, tenants=tenants, open=open, net=net)
        elif r == "prekeys":
            out["/prekeys"] = Prekeys(key, fetcher, kv, clock, tenants=tenants, open=open, net=net)
        elif r == "release":
            from .release import KeyRelease

            out["/release"] = KeyRelease(key, fetcher, kv, clock, tenants=tenants, open=open, net=net)
        elif r == "sequencer":
            out["/sequencer"] = LogService(key, kv, clock, net)  # (the sequencer, with the log API: C.G.5)
        elif r == "witness":
            out["/witness"] = Witness(key, fetcher, kv, clock)
        elif r == "push":
            from .platform_push import WebPush

            out["/push"] = push = Push(key, kv, clock, net)
            for sender in (WebPush(key.seed, public_url), *platforms):
                push.add(sender)
        elif r == "host":
            out["/host"] = Host(key, kv, clock, net, base_url=public_url, fetcher=fetcher, **host)
        elif r == "webmention":
            from .webmention import Webmentions

            out["/webmention"] = Webmentions(key, kv, clock, net)
        elif r in AGG_ROLES:
            from . import aggregate

            cls = {"heads": aggregate.Heads, "query": aggregate.Query, "cache": aggregate.Cache}[r]
            out["/" + r] = cls(key, agg, kv, clock, net)
        else:
            from .services import RoleContext, role

            make = role(r)
            if make is None:
                raise ValueError(f"unknown role {r!r} (roles: {', '.join(ROLES + AGG_ROLES)}, or a part's)")
            out["/" + r] = make(RoleContext(key, kv, clock, net, fetcher, public_url))
    # this server's decisions, enforced by each role that carries content (coulomb.moderation)
    for svc in out.values():
        if isinstance(svc, Host):
            svc.moderate(mod)
        elif isinstance(svc, Sequencer):
            svc.mod = mod
        svc.moderation = mod
    if agg is not None and agg.mod is None:
        agg.moderate(mod)
    host_role = out.get("/host")
    if "/webmention" in out:  # (it receives for the sites hosted here: none without a host)
        out["/webmention"].host = host_role if isinstance(host_role, Host) else None
    if isinstance(host_role, Host):  # (its invites hand out the inbox and prekeys: those it hosts may enroll)
        for path in ("/inbox", "/prekeys"):
            if isinstance(out.get(path), IdentityService):
                out[path].admits = host_role.hosts
    if net is None:  # (calls between this server's own roles stay in-process; others go over HTTP)
        from .loopback import LoopNet

        loop = LoopNet(out, public_url)
        for svc in out.values():
            if getattr(svc, "net", "absent") is None:
                svc.net = loop
    return out


def moderation_of(roles: dict[str, Service]):
    """The moderation the roles share (coulomb.moderation.Moderation), or None."""
    return next((getattr(s, "moderation", None) for s in roles.values()), None)


WELL_KNOWN = "/.well-known/coulomb.json"
SECURITY_TXT = "/.well-known/security.txt"
HANDLE_PATH = "/.well-known/coulomb-handle"  # (coulomb.handles.WELL_KNOWN)


def server_info(roles: dict[str, Service], public_url: str, open: bool = False, web: bool = False) -> dict:
    """What GET /.well-known/coulomb.json says: where each role answers, and
    who may use them (enrolling: "open" -- any identity listing a service
    here -- or "listed"; sign-up on the content host: "open" or "invite")."""
    from .ids import b32

    key = next(iter(roles.values())).key.public if roles else None
    info = {"coulomb": 1, "url": public_url, "key": b32(key) if key else None,
            "roles": {s.kind: public_url + (getattr(s, "public_path", None) or path.strip("/")) + "/"
                      for path, s in roles.items()},
            "enroll": "open" if open else "listed"}
    host = roles.get("/host")
    if isinstance(host, Host):
        info["sites"] = host.sites_url + "{name}/"
        info["signup"] = "open" if host.open_signup else "invite"
    push = roles.get("/push")
    if isinstance(push, Push) and push.platforms:
        from .platform_push import b64url

        info["push"] = {"platforms": sorted(push.platforms)}
        if "webpush" in push.platforms:  # (the applicationServerKey browsers subscribe with)
            info["push"]["vapid"] = b64url(push.platforms["webpush"].public)
    info["web"] = public_url + "app/" if web else None
    agg = next((s.agg for s in roles.values() if s.kind in AGG_ROLES), None)
    if agg is not None:
        info["aggregate"] = agg.trusted.describe()
        if agg.search is not None and "/query" in roles:
            info["aggregate"]["search"] = agg.search.describe()
        if "/cache" in roles:
            info["cache"] = public_url + "c/{identity}/{path}"
    return info


PEER = "x-coulomb-peer"  # (set by the handler from the connection, never taken from the client)


def peer_headers(headers, address: str | None, trust_proxy: bool = False) -> dict:
    """A request's headers, lower-cased, with PEER set to the client's address:
    the connection's, or (behind a proxy this server trusts) the last address
    in X-Forwarded-For, which that proxy wrote. Whatever the client sent as
    PEER is dropped."""
    h = {k.lower(): v for k, v in headers.items() if k.lower() != PEER}
    if trust_proxy and h.get("x-forwarded-for"):
        address = h["x-forwarded-for"].split(",")[-1].strip() or address
    if address:
        h[PEER] = address
    return h


def respond(roles: dict[str, Service], method: str, path: str, body: bytes = b"", headers: dict | None = None,
            web=None, info: dict | None = None) -> tuple[int, dict, bytes]:
    """(status, headers, body) for one HTTP request. `headers`: the
    request's, lower-case names. `web`: the browser front end
    (coulomb_app.hosted), at / and /app/. `info`: what
    /.well-known/coulomb.json says (`server_info`)."""
    from . import metrics

    t = time.perf_counter()
    metrics.took_wait()
    status, out_headers, out = _respond(roles, method, path, body, headers, web, info)
    area = _area(roles, path)
    metrics.observe("request.wait" if metrics.took_wait() else "request",  # (a long poll: waiting, not work)
                    (time.perf_counter() - t) * 1000, area=area, method=method if method in _METHODS else "other")
    if status >= 500:
        metrics.count("request.5xx", area=area)
    status, out_headers, out = validated(method, status, out_headers, out, headers)
    return status, {"X-Content-Type-Options": "nosniff", **out_headers}, out


def validated(method: str, status: int, out_headers: dict, out: bytes, headers: dict | None):
    """A file readers must check each time (Cache-Control: no-cache, or max-age=0: a
    site's heads, identity) gets an ETag, and a reader holding that version gets 304 and
    no body: a poll that finds nothing new costs a few bytes."""
    cc = next((v for k, v in out_headers.items() if k.lower() == "cache-control"), "").lower()
    if (method not in ("GET", "HEAD") or status != 200 or "no-store" in cc or "private" in cc
            or not ("no-cache" in cc or "max-age=0" in cc)):
        return status, out_headers, out
    tag = '"' + hashlib.blake2b(out, digest_size=16).hexdigest() + '"'
    out_headers = {**out_headers, "ETag": tag}
    asked = (headers or {}).get("if-none-match")
    if asked and (asked.strip() == "*" or tag in [x.strip().removeprefix("W/") for x in asked.split(",")]):
        keep = {k: v for k, v in out_headers.items() if k.lower() != "content-type"}
        return 304, keep, b""
    return status, out_headers, out


_METHODS = frozenset(("GET", "HEAD", "POST", "PUT", "DELETE", "OPTIONS"))
_APP_AREAS = frozenset((  # (the rest: "app/other"; a script or style: "app/static")
    "events", "media", "post", "react", "messages", "rooms", "chats", "circle", "circles", "groups", "settings",
    "devices", "login", "logout", "signup", "follow", "unfollow", "emoji", "notifications", "notices", "search",
    "profile", "thread", "edit", "people", "inbox", "join", "move-in", "recovery", "reports", "admin", "private",
    "page", "offline", "archive", "password", "refresh", "elsewhere"))


def _area(roles: dict, path: str) -> str:
    """A request's kind, for its timing: a role, or the app's page or action, from a fixed
    list -- never what a reader names (a site, a post), nor any word a client sends."""
    parts = path.split("?", 1)[0].strip("/").split("/")
    first = parts[0]
    if first.startswith("@"):
        return "app/people"
    if first == "app":
        second = parts[1] if len(parts) > 1 else ""
        if "." in second:
            return "app/static"
        return "app/" + (second if second in _APP_AREAS else "other" if second else "")
    if "/" + first in roles:
        return first
    if first == "wm" and "/webmention" in roles:
        return "webmention"
    return (first or "/") if first in ("s", ".well-known", "") else "other"


def respond_sites(roles: dict[str, Service], method: str, path: str, headers: dict | None = None,
                  web=None) -> tuple[int, dict, bytes]:
    """A request to the sites' own address (`Host.sites_url`): /<name>/<path>."""
    host = roles.get("/host")
    path = path.split("?")[0]
    if not isinstance(host, Host):
        return 404, {"X-Content-Type-Options": "nosniff"}, b""
    prefix = "/" + host.sites_url.split("://", 1)[-1].partition("/")[2]
    if prefix != "/" and path.startswith(prefix):  # (a proxy that passes the path on)
        path = path[len(prefix) - 1:]
    if method == "OPTIONS":
        return 204, dict(CORS), b""
    if method not in ("GET", "HEAD"):
        return 405, {"Allow": "GET", **CORS}, b""
    view = _site_view(web, headers, path.lstrip("/"))
    if view is not None:
        return 303, {"Location": host.base_url + view.lstrip("/")}, b""
    status, out_headers, out = host.serve(path.lstrip("/"))
    status, out_headers, out = validated(method, status, out_headers, out, headers)
    return status, {**out_headers, **CORS}, out if method == "GET" else b""


def _site_view(web, headers: dict | None, path: str) -> str | None:
    """A browser opening a site's page, with a web front end here: its own
    view of it instead (a person's posts, tags, a post), never the
    published HTML on our origin. Readers (no Sec-Fetch-Dest: document)
    get the files."""
    if web is None or (headers or {}).get("sec-fetch-dest") != "document":
        return None
    return web.site_view(path)


def _respond(roles, method, path, body, headers, web, info):
    full, path = path, path.split("?")[0]
    if web is not None and (path == "/" or path == "/app" or path.startswith(("/app/", "/@"))
                            or (web.static_app and path.startswith("/static-app/"))):
        return web.handle(method, full, body, headers or {})  # (with its query: the emoji picker's search)
    if method == "OPTIONS":
        return 204, dict(CORS), b""
    if (elsewhere := _agg_elsewhere(roles, path)) is not None:
        return elsewhere
    host = roles.get("/host")
    if info is None and isinstance(host, Host):  # (in-process callers: what main() would say, less the web)
        info = server_info(roles, host.base_url, any(getattr(s, "open", False) for s in roles.values()))
    if path.startswith("/app/join/") and method in ("GET", "HEAD"):  # (no web front end here)
        return 200, {"Content-Type": "text/html; charset=utf-8", "Referrer-Policy": "no-referrer"}, (
            b"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            b"<title>Coulomb invite</title><p>Open this link in the Coulomb app.</p>")
    if path == SECURITY_TXT and getattr(web, "security_contact", None):
        return 200, {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "max-age=3600"}, \
            web.security_txt().encode() if method == "GET" else b""
    if path == WELL_KNOWN and info is not None:
        if method not in ("GET", "HEAD"):
            return 405, {"Allow": "GET", **CORS}, b""
        import json

        out = json.dumps(info, indent=1).encode()
        return 200, {"Content-Type": "application/json", "Cache-Control": "max-age=300", **CORS}, \
            out if method == "GET" else b""
    if path == HANDLE_PATH and isinstance(host, Host):  # (coulomb.handles: name -> identity)
        if method not in ("GET", "HEAD"):
            return 405, {"Allow": "GET", **CORS}, b""
        name = urllib.parse.parse_qs(full.partition("?")[2]).get("name", [""])[0]
        out = host.handle_answer(name)
        if out is None:
            return 404, {"Cache-Control": "max-age=60", **CORS}, b""
        return 200, {"Content-Type": "application/json", "Cache-Control": "max-age=300", **CORS}, \
            out if method == "GET" else b""
    if path.startswith("/s/") and isinstance(host, Host):
        if method not in ("GET", "HEAD"):
            return 405, {"Allow": "GET", **CORS}, b""
        if host.separate:  # (never user files on the web front end's origin; old links still work)
            return 301, {"Location": host.sites_url + full[3:], **CORS}, b""
        view = _site_view(web, headers, path[3:])
        if view is not None:
            return 303, {"Location": view}, b""
        status, headers, out = host.serve(path[3:])
        return status, {**headers, **CORS}, out if method == "GET" else b""
    wm = roles.get("/webmention")
    if path.startswith("/wm/") and wm is not None:
        return wm.http(method, full, body, headers or {})
    cache = roles.get("/cache")
    if path.startswith("/c/") and cache is not None:
        if method not in ("GET", "HEAD"):
            return 405, {"Allow": "GET", **CORS}, b""
        status, headers, out = cache.serve(path[3:])
        return status, {**headers, **CORS}, out if method == "GET" else b""
    svc = roles.get("/" + path.strip("/"))
    if svc is None:
        return 404, dict(CORS), b""
    if method != "POST":
        return 405, {"Allow": "POST", **CORS}, b""
    if len(body) > svc.max_request:
        return 413, dict(CORS), b""
    from . import metrics
    from .services import took_op

    took_op()
    out = svc.handle(body)  # (which ops, and from where: this server's own accounts, in-process, or the network)
    metrics.count("service.op", role=svc.kind or "other", op=took_op(), via="here" if headers is None else "net")
    return 200, {"Content-Type": "application/cbor", **CORS}, out


REQUEST_TIMEOUT_S = 60  # a socket idle this long is closed (waits inside the server, as long polls do, don't count)


def body_length(v) -> int | None:
    """A request's Content-Length as a count of bytes; None when it isn't one
    (negative, or not a number: reading "-1" bytes would read everything)."""
    v = (v or "0").strip()
    return int(v) if v.isascii() and v.isdigit() else None


def max_request(roles: dict[str, Service]) -> int:
    return max(s.max_request for s in roles.values())


def dispatch(roles: dict[str, Service], path: str, body: bytes) -> tuple[int, bytes]:
    status, _, out = respond(roles, "POST", path, body)
    return status, out


def wsgi_app(roles: dict[str, Service], web=None, info: dict | None = None, sites: bool = False):
    """A WSGI application serving `roles` (and `web`, the browser front end;
    `info`, the well-known description). `sites`: serve only the sites, for
    their own address (`Host.sites_url`)."""
    limit = 0 if sites else max(max_request(roles), web.max_request if web else 0)

    def app(environ, start_response):
        n = body_length(environ.get("CONTENT_LENGTH"))
        if n is None:
            start_response(STATUS[400], list(CORS.items()))
            return [b""]
        if n > limit:
            start_response(STATUS[413], list(CORS.items()))
            return [b""]
        body = environ["wsgi.input"].read(n) if n else b""
        hdrs = {k[5:].lower().replace("_", "-"): v for k, v in environ.items() if k.startswith("HTTP_")}
        qs = environ.get("QUERY_STRING")
        path = environ.get("PATH_INFO", "") + (f"?{qs}" if qs else "")
        method = environ.get("REQUEST_METHOD", "GET")
        status, headers, out = respond_sites(roles, method, path, hdrs, web) if sites else \
            respond(roles, method, path, body, hdrs, web, info)
        start_response(STATUS.get(status) or f"{status} {HTTPStatus(status).phrase}",
                       [*headers.items(), *([("Content-Length", str(len(out)))] if status != 304 else [])])
        if isinstance(out, bytes):
            return [out]
        return (bytes(out[i:i + (1 << 20)]) for i in range(0, len(out), 1 << 20))  # (a mapped file: in pieces)

    return app


def serve(roles: dict[str, Service], host: str = "127.0.0.1", port: int = 8080,
          tls: tuple[str, str] | None = None, web=None, info: dict | None = None,
          sites: tuple[str, int] | None = None, trust_proxy: bool = False, unix: str | None = None,
          sites_unix: str | None = None):  # pragma: no cover -- a socket
    """Serve until stopped; `sites`: (host, port) to serve the sites on as
    well, for their own address. `trust_proxy`: a proxy in front says who
    the client is (X-Forwarded-For). `unix`, `sites_unix`: socket paths to
    listen on instead (a worker behind coulomb.router)."""
    import socketserver
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    limit = max(max_request(roles), web.max_request if web else 0)

    def quiet(handle_error):
        def handle(self, request, client_address):
            import sys

            if isinstance(sys.exc_info()[1], ConnectionError):
                return  # (the client went away: a page left mid-request, a long poll given up)
            handle_error(self, request, client_address)
        return handle

    class Server(ThreadingHTTPServer):
        handle_error = quiet(ThreadingHTTPServer.handle_error)

    class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        handle_error = quiet(socketserver.UnixStreamServer.handle_error)

        def server_bind(self):
            Path(self.server_address).unlink(missing_ok=True)
            super().server_bind()
            os.chmod(self.server_address, 0o600)  # (only this user: the router)

    def listen(where, handler):
        return UnixServer(where, handler) if isinstance(where, str) else Server(where, handler)

    class S(BaseHTTPRequestHandler):
        timeout = REQUEST_TIMEOUT_S  # (on the socket: a client that stops sending is let go)

        def _go(self, method):
            status, headers, out = respond_sites(roles, method, self.path,
                                                 {k.lower(): v for k, v in self.headers.items()}, web)
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            if status != 304:  # (its length would be the file's, not this empty answer's)
                self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(out)

        def do_GET(self):
            self._go("GET")

        def do_HEAD(self):
            self._go("HEAD")

        def do_OPTIONS(self):
            self._go("OPTIONS")

        def do_POST(self):
            self._go("POST")

        def log_message(self, *a):
            pass

    if sites or sites_unix:
        threading.Thread(target=listen(sites_unix or sites, S).serve_forever, daemon=True).start()

    class H(BaseHTTPRequestHandler):
        timeout = REQUEST_TIMEOUT_S

        def _go(self, method):
            n = body_length(self.headers.get("Content-Length"))
            if n is None or n > limit:
                self.send_response(400 if n is None else 413)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                return
            peer = self.client_address[0] if isinstance(self.client_address, tuple) else None  # (unix: none)
            big = n > BIG_BODY
            if big and not _BIG.acquire(timeout=BIG_WAIT_S):
                self.send_response(503)
                for k, v in (("Retry-After", "5"), ("Content-Length", "0"), ("Connection", "close")):
                    self.send_header(k, v)
                self.end_headers()
                self.close_connection = True
                return
            try:
                status, headers, out = respond(roles, method, self.path, self.rfile.read(n) if n else b"",
                                               peer_headers(self.headers, peer, trust_proxy), web, info)
            finally:
                if big:
                    _BIG.release()
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            if status != 304:  # (its length would be the file's, not this empty answer's)
                self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(out)

        def do_POST(self):
            self._go("POST")

        def do_GET(self):
            self._go("GET")

        def do_HEAD(self):
            self._go("HEAD")

        def do_OPTIONS(self):
            self._go("OPTIONS")

        def log_message(self, *a):
            pass

    srv = listen(unix or (host, port), H)
    if tls and not unix:
        import ssl

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(*tls)

        class TLS(Server):
            def finish_request(self, request, client_address):
                # (the handshake in the request's own thread, with a deadline:
                # on the listening socket, one silent client would hold up all)
                request.settimeout(REQUEST_TIMEOUT_S)
                try:
                    request = ctx.wrap_socket(request, server_side=True)
                except (ssl.SSLError, OSError):
                    return
                try:  # (wrapping took over the socket: this one is closed here)
                    super().finish_request(request, client_address)
                finally:
                    request.close()

        srv.server_close()
        srv = TLS((host, port), H)
    srv.serve_forever()


def load_key(path: str, signing: str | None = None) -> SigningKey:
    """The server's key at `path`, created if missing (`signing`: a
    `suites.SIGN_PRESETS` name, default `suites.SIGN_DEFAULT`). The file is
    the key's 32-byte seed, then what it signs with (`crypto.key_file`); a
    bare seed (keys made before) signs with Ed25519. That is fixed when the
    key is made: another kind is another public key, and so a new service to
    everyone who knows this one."""
    from . import suites
    from .crypto import CryptoError, key_file
    from .durable import write_atomic

    kp = Path(path)
    if not kp.exists():
        kp.parent.mkdir(parents=True, exist_ok=True)
        spec = suites.sign_spec(signing or suites.SIGN_DEFAULT)
        write_atomic(kp, key_file(SigningKey.generate(*spec)), 0o600)  # (never readable by others, never half written)
    try:
        key = SigningKey.from_file(kp.read_bytes())
    except CryptoError:
        raise SystemExit(f"{kp}: not a key (cut short?) -- restore it from a backup; a new one is a new service") from None
    if signing is not None and suites.sign_preset(key.spec) != signing:
        raise SystemExit(f"{kp}: this key makes {suites.sign_preset(key.spec) or 'other'} signatures; another kind "
                         "would be another public key (a new service): move the key aside to make a new one")
    return key


# --- where the server's files go (the only place defaults for them are chosen) ----------


def default_path(store: str, name: str) -> str | None:
    """Where `name` goes when no path was given: where it already is in the current
    folder (servers set up before keep their identity), else beside a SQLite store;
    None for an in-memory store (nothing to keep, nothing written)."""
    if Path(name).exists():
        return name
    if store.startswith("memory"):
        return None
    if store.startswith("sqlite:///"):
        return str(Path(store[len("sqlite:///"):]).parent / name)
    return name


def web_dir(a) -> str:
    """Where --web keeps its accounts."""
    if a.web_dir:
        return a.web_dir
    if a.dev:
        return str(Path(a.dev) / "web")
    path = default_path(a.store, "web-accounts")
    return os.path.abspath(path) if path else tempfile.mkdtemp(prefix="coulomb-web-")


def server_key(a) -> SigningKey:
    from . import suites

    path = a.key or default_path(a.store, "service.key")
    signing = getattr(a, "signing", None)
    return load_key(path, signing) if path else SigningKey.generate(*suites.sign_spec(signing or suites.SIGN_DEFAULT))


class ConfigError(ValueError):
    pass


# [table] key -> (argparse dest, type); "" is the top level
CONFIG = {
    "": {"public_url": ("public_url", str), "listen": ("listen", str), "store": ("store", str),
         "key": ("key", str), "signing": ("signing", str), "open": ("open", bool), "tenants": ("tenant", list),
         "owners": ("owner", list),
         "trust_proxy": ("trust_proxy", bool), "workers": ("workers", int)},
    "host": {"open_signup": ("open_signup", bool), "quota_mb": ("quota_mb", int), "cdn": ("cdn", str),
             "relay_followers": ("relay_followers", int), "signups_hour": ("signups_hour", int),
             "signups_source_day": ("signups_source_day", int), "budget_mb": ("budget_mb", int)},
    "web": {"enabled": ("web", bool), "dir": ("web_dir", str), "remember_days": ("web_remember_days", int),
            "apps": ("web_apps", list), "browser_device": ("web_browser_device", bool),
            "public": ("web_public", bool), "noindex": ("web_noindex", bool),
            "pages": ("web_pages", str), "security_contact": ("web_security_contact", str),
            "static_app": ("web_static_app", bool),
            "visitor_lookups_minute": ("web_visitor_lookups_minute", int),
            "visitor_lookups_burst": ("web_visitor_lookups_burst", int),
            "visitor_searches_minute": ("web_visitor_searches_minute", int),
            "visitor_searches_burst": ("web_visitor_searches_burst", int),
            "unchecked_days": ("web_unchecked_days", float), "unchecked_posts": ("web_unchecked_posts", int),
            "unchecked_gap_hours": ("web_unchecked_gap_hours", float),
            "unchecked_staff_fades": ("web_unchecked_staff_fades", bool),
            "standin": ("web_standin", str), "standin_wait_days": ("web_standin_wait_days", float),
            "pyodide": ("web_pyodide", str), "archive_opener": ("archive_opener", str)},
    "tls": {"cert": ("tls_cert", str), "key": ("tls_key", str)},
    "apns": {"key": ("apns_key", str), "key_id": ("apns_key_id", str), "team": ("apns_team", str),
             "topic": ("apns_topic", str)},
    "fcm": {"account": ("fcm_account", str)},
    "sites": {"url": ("sites_url", str), "listen": ("sites_listen", str), "s3": ("sites_s3", str),
              "s3_region": ("sites_s3_region", str), "copy": ("sites_copy", str), "spool": ("sites_spool", str),
              "cache_mb": ("sites_cache_mb", int)},
    "metrics": {"listen": ("metrics_listen", str)},
    "mail": {"host": ("mail_host", str), "port": ("mail_port", int), "user": ("mail_user", str),
             "password_file": ("mail_password_file", str), "from": ("mail_from", str),
             "reset_wait_hours": ("mail_reset_wait_hours", float)},
    "aggregate": {"dir": ("agg_dir", str), "trust": ("trust", list), "trust_seed": ("trust_seed", list),
                  "trust_hops": ("trust_hops", int), "trust_list": ("trust_list", list),
                  "trust_local": ("trust_local", bool), "block": ("block", list), "block_list": ("block_list", list),
                  "labelers": ("labeler", list), "drop_labels": ("drop_label", list),
                  "block_hashes": ("block_hash", list), "cache_media": ("cache_media", bool),
                  "search": ("search", bool), "search_days": ("search_days", int),
                  "search_max_posts": ("search_max_posts", int), "search_max_mb": ("search_max_mb", int),
                  "search_fetch": ("search_fetch", int), "search_qps": ("search_qps", int)},
}
PATHS = {"key", "web_dir", "web_pages", "sites_copy", "sites_spool", "tls_cert", "tls_key", "apns_key", "fcm_account", "agg_dir"}  # (relative to the config file's folder)


def platform_senders(apns_key: str | None = None, apns_key_id: str | None = None, apns_team: str | None = None,
                     apns_topic: str | None = None, fcm_account: str | None = None) -> list:
    """The APNs and FCM senders configured (`apns_key`: the .p8's text;
    `fcm_account`: the service account's JSON)."""
    import json

    from .platform_push import FCM, APNs

    out = []
    if apns_key:
        if not (apns_key_id and apns_team and apns_topic):
            raise SystemExit("coulomb-serve: an APNs key needs its key id, team id and topic (the app's bundle id)")
        out.append(APNs(apns_key, apns_key_id, apns_team, apns_topic))
    if fcm_account:
        out.append(FCM(json.loads(fcm_account)))
    return out


def sites_bucket(url: str, region: str = "auto"):
    """The sites' object storage, from https://ENDPOINT/BUCKET[/PREFIX] and the
    COULOMB_S3_KEY and COULOMB_S3_SECRET environment variables."""
    from .transport import S3Target

    scheme, _, rest = url.partition("://")
    host, _, path = rest.partition("/")
    bucket, _, prefix = path.strip("/").partition("/")
    key, secret = os.environ.get("COULOMB_S3_KEY"), os.environ.get("COULOMB_S3_SECRET")
    if scheme not in ("http", "https") or not host or not bucket:
        raise SystemExit(f"coulomb-serve: --sites-s3 is https://ENDPOINT/BUCKET[/PREFIX] (not {url})")
    if not (key and secret):
        raise SystemExit("coulomb-serve: --sites-s3 needs COULOMB_S3_KEY and COULOMB_S3_SECRET in the environment")
    return S3Target(f"{scheme}://{host}", bucket, key, secret, region, prefix + "/" if prefix else "")


def load_config(path: str) -> dict:
    """Argument defaults from a TOML config file (see the module doc).
    Unknown keys and wrong types are errors, so a typo doesn't quietly
    leave something on or off."""
    import tomllib

    f = Path(path)
    try:
        doc = tomllib.loads(f.read_text())
    except OSError as e:
        raise ConfigError(f"{path}: {e.strerror or e}") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from None
    here = f.resolve().parent
    out: dict = {}

    def where(table, k):
        return f"{path}: {'[' + table + '] ' if table else ''}{k}"

    for table, items in doc.items():
        if table == "roles":
            if not isinstance(items, dict):
                raise ConfigError(f"{path}: [roles] is a table of role = true/false")
            for r, on in items.items():
                if r not in ROLES + AGG_ROLES:
                    raise ConfigError(f"{where('roles', r)}: no such role (roles: {', '.join(ROLES + AGG_ROLES)})")
                if not isinstance(on, bool):
                    raise ConfigError(f"{where('roles', r)} must be true or false")
            on = [r for r in ROLES + AGG_ROLES if items.get(r)]
            if not on:
                raise ConfigError(f"{path}: [roles] turns every role off")
            out["roles"] = ",".join(on)
            continue
        if table == "text":  # (the operator's words on some pages: coulomb_app.server_text)
            from coulomb_app.server_text import TEXTS

            if not isinstance(items, dict):
                raise ConfigError(f"{path}: [text] is a table of name = \"Markdown\"")
            for k, v in items.items():
                if k not in TEXTS:
                    raise ConfigError(f"{where('text', k)}: no such text (texts: {', '.join(TEXTS)})")
                if not isinstance(v, str):
                    raise ConfigError(f"{where('text', k)} must be text")
            out["web_text"] = [f"{k}={v}" for k, v in items.items() if v.strip()]
            continue
        scope, pairs = (table, items) if isinstance(items, dict) else ("", {table: items})
        if scope not in CONFIG:
            raise ConfigError(f"{path}: no such setting or table {table!r}")
        for k, v in pairs.items():
            if k not in CONFIG[scope]:
                raise ConfigError(f"{where(scope, k)}: no such setting")
            dest, typ = CONFIG[scope][k]
            if typ is int and isinstance(v, bool) or not isinstance(v, typ) \
                    or typ is list and not all(isinstance(x, str) for x in v):
                kind = {str: "text", bool: "true or false", int: "a whole number", list: "a list of texts"}[typ]
                raise ConfigError(f"{where(scope, k)} must be {kind}")
            if dest in PATHS and not Path(v).is_absolute():
                v = str(here / v)
            elif dest == "store" and v.startswith("sqlite:///") and not Path(v[10:]).is_absolute():
                v = f"sqlite:///{here / v[10:]}"
            if dest == "listen":
                try:
                    out["host"], out["port"] = _listen(v)
                except ValueError:
                    raise ConfigError(f"{where(scope, k)} is host:port, e.g. 127.0.0.1:8080") from None
                continue
            if dest == "sites_listen":
                try:
                    _listen(v)
                except ValueError:
                    raise ConfigError(f"{where(scope, k)} is host:port, e.g. 127.0.0.1:8081") from None
            out[dest] = v
    return out


def _listen(v: str) -> tuple[str, int]:
    h, sep, port = v.rpartition(":")
    if not sep or not port.isdigit():
        raise ValueError(v)
    return h.strip("[]") or "127.0.0.1", int(port)


def _with_config(p, argv) -> None:
    """Set the parser's defaults from --config, if given (flags still win)."""
    import argparse

    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--config")
    c, _ = pre.parse_known_args(argv)
    if c.config:
        known = {a.dest for a in p._actions}
        try:
            p.set_defaults(**{k: v for k, v in load_config(c.config).items() if k in known})
        except ConfigError as e:
            p.error(str(e))


def parse_args(argv=None):
    import argparse

    p = argparse.ArgumentParser(prog="coulomb-serve", description=__doc__.split("\n\n")[0])
    p.add_argument("--config", metavar="FILE", help="settings from a TOML file (see the docs); flags win")
    p.add_argument("--check-config", action="store_true",
                   help="check the settings (with --config: the file) and stop: exit status 0 if they're usable")
    p.add_argument("--dev", metavar="DIR", help="a self-contained server in DIR: every role, open, its key and "
                                               "store inside (delete DIR to start over)")
    p.add_argument("--invite", action="append", default=[], metavar="NAME",
                   help="print an invite for a site called NAME (repeatable; with the host role)")
    p.add_argument("--roles", default="all", help="comma-separated: " + ", ".join(ROLES) + ", or all (with "
                   "the head relay, for this server's sites); and the aggregation roles " + ", ".join(AGG_ROLES)
                   + " (only when named, e.g. all,query)")
    p.add_argument("--key", help="the server's signing key, created if missing (default: service.key beside "
                                 "a sqlite store; none is kept with memory:)")
    p.add_argument("--signing", choices=["classic", "standard", "all"],
                   help="which signatures a new server key makes (default: standard, Ed25519 + ML-DSA-65 where "
                        "it counts); kept beside the key, which keeps it")
    p.add_argument("--store", default="memory:", help='"memory:", "sqlite:///path" or "postgres://…"')
    p.add_argument("--open", action="store_true", help="any identity listing this server may enroll")
    p.add_argument("--open-signup", action="store_true", help="the content host takes anyone, no invite needed")
    p.add_argument("--owner", action="append", default=[], metavar="ID",
                   help="an identity with every moderation power here (its staff page: /app/admin); repeatable")
    p.add_argument("--web", action="store_true", help="a browser front end at /app/: sign up, post, read, follow "
                                                      "and message with no app (for testing; --dev includes it)")
    p.add_argument("--web-dir", metavar="DIR", help="where --web keeps its accounts (default: DIR/web with --dev, "
                                                     "else web-accounts beside a sqlite store, or a temporary folder with memory:)")
    p.add_argument("--archive-opener", metavar="CMD",
                   help="a command of an older coulomb that opens accounts moved here from it "
                        "(e.g. 'uvx --from coulomb==0.9 coulomb-app'; coulomb_app.archive)")
    p.add_argument("--web-remember-days", type=int, default=30, metavar="N",
                   help="--web keeps browsers signed in for N days, across restarts (0: 12 hours, until a restart)")
    p.add_argument("--web-apps", default="social,chat,gallery", metavar="A,B",
                   help="--web's parts: social (posts, sites, Everyone), chat (messages), gallery (picture posts)")
    p.add_argument("--web-browser-device", action="store_true",
                   help="--web's pages run each account's browser device (messages in the page, design C.L.7; "
                        "loads Pyodide, see --web-pyodide)")
    p.add_argument("--web-public", action="store_true",
                   help="--web shows what's public here to anyone, without signing in: Everyone, articles, "
                        "people's pages, posts, the gallery and listed rooms, read-only")
    p.add_argument("--web-noindex", action="store_true",
                   help="--web's pages and images ask search engines not to index them (X-Robots-Tag)")
    p.add_argument("--web-text", action="append", default=None, metavar="NAME=MARKDOWN",
                   help="the operator's words on one of --web's pages (names: coulomb_app.server_text.TEXTS; "
                        "in the config file, [text]); repeatable")
    p.add_argument("--web-pages", metavar="DIR", default=None,
                   help="the server's own pages for --web: a folder of .md files (01-About.md: first, "
                        "as About), linked from every page's foot")
    p.add_argument("--web-visitor-lookups-minute", type=int, default=6, metavar="N",
                   help="handles on other servers someone not signed in may look up from one address, a minute "
                        "(opening /@name@host); 0: none")
    p.add_argument("--web-visitor-lookups-burst", type=int, default=3, metavar="N",
                   help="... and at once")
    p.add_argument("--web-visitor-searches-minute", type=int, default=12, metavar="N",
                   help="searches someone not signed in may make from one address, a minute; 0: none")
    p.add_argument("--web-visitor-searches-burst", type=int, default=4, metavar="N",
                   help="... and at once")
    p.add_argument("--web-unchecked-days", type=float, default=14, metavar="DAYS",
                   help="someone recovered without their recovery key is marked for those who don't follow "
                        "them until this long has passed...")
    p.add_argument("--web-unchecked-posts", type=int, default=10, metavar="N",
                   help="... and they've posted this often since (those who follow them: until they trust it)")
    p.add_argument("--web-unchecked-gap-hours", type=float, default=24, metavar="HOURS",
                   help="... counting at most one post this often")
    p.add_argument("--web-unchecked-staff-fades", action="store_true",
                   help="staff recovered without their recovery key get their powers back once it fades as "
                        "above, not only when an owner trusts it")
    p.add_argument("--web-standin", choices=("offer", "default", "off"), default="offer",
                   help="sign-up offers \"the server can stand in for me\" (a reset of the password and "
                        "recovery key, by an admin), pre-chosen with default")
    p.add_argument("--web-standin-wait-days", type=float, default=3, metavar="DAYS",
                   help="a stand-in reset takes effect this long after an admin starts it (the account can "
                        "cancel it meanwhile)")
    p.add_argument("--mail-host", metavar="HOST", default=None,
                   help="an SMTP relay for recovery email (confirming addresses, reset links); none: no email")
    p.add_argument("--mail-port", type=int, default=587, metavar="N", help="... its port (465: TLS; else STARTTLS)")
    p.add_argument("--mail-user", metavar="NAME", default=None, help="... the name to sign in to it with")
    p.add_argument("--mail-password-file", metavar="FILE", default=None, help="... a file holding its password")
    p.add_argument("--mail-from", metavar="ADDRESS", default=None, help="... the address mail is from")
    p.add_argument("--mail-reset-wait-hours", type=float, default=24, metavar="HOURS",
                   help="a reset asked for by email takes effect this long after (the account can cancel it)")
    p.add_argument("--web-security-contact", metavar="URI", default=None,
                   help="/.well-known/security.txt's Contact (mailto:… or https://…)")
    p.add_argument("--web-static-app", action="store_true",
                   help="/static-app/: the app with no server for anyone to set up on GitHub Pages (a guide and "
                        "a zip), and its files for their copies to update from")
    p.add_argument("--web-pyodide", metavar="URL", default=None,
                   help="where --web-browser-device pages load Pyodide from (a URL ending in /; default: jsDelivr, its files checked against pinned hashes)")
    p.add_argument("--quota-mb", type=int, default=1024, help="bytes per site on the content host, in MB")
    p.add_argument("--signups-hour", type=int, default=100, metavar="N",
                   help="with --open-signup: sign-ups without an invite an hour on this server (0: no bound)")
    p.add_argument("--signups-source-day", type=int, default=3, metavar="N",
                   help="with --open-signup: sign-ups without an invite a day from one address (0: no bound)")
    p.add_argument("--budget-mb", type=int, default=0, metavar="MB",
                   help="with --open-signup: sign-up without an invite closes once the sites here keep this "
                        "much together; invites still work (0: no budget)")
    p.add_argument("--relay-followers", type=int, default=1, metavar="N",
                   help="the head relay also carries a site elsewhere that names it once N accounts here "
                        "follow it (0: only this server's sites)")
    p.add_argument("--tenant", action="append", default=[], metavar="ID=URL",
                   help="serve this identity (found at URL); repeatable")
    p.add_argument("--host", default="127.0.0.1", help="the address to listen on (0.0.0.0: every interface)")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--trust-proxy", action="store_true",
                   help="a reverse proxy in front says who each client is (X-Forwarded-For)")
    p.add_argument("--workers", type=int, default=0, metavar="N",
                   help="N worker processes behind a router in this one: each signed-in account is held by "
                        "one of them (needs a store on disk: --store sqlite:///... or --dev)")
    p.add_argument("--worker-id", help=argparse.SUPPRESS)  # (a worker of --workers: coulomb.placement)
    p.add_argument("--listen-unix", help=argparse.SUPPRESS)
    p.add_argument("--sites-unix", help=argparse.SUPPRESS)
    p.add_argument("--public-url", help="where others reach this server (default http://HOST:PORT/)")
    p.add_argument("--tls-cert", help="serve https with this certificate (PEM) ...")
    p.add_argument("--tls-key", help="... and this key")
    p.add_argument("--sites-url", help="serve sites from this address of their own (with --sites-listen)")
    p.add_argument("--sites-listen", metavar="HOST:PORT", help="... listening here for it")
    p.add_argument("--sites-s3", metavar="URL", help="keep the sites in object storage (S3, R2, B2, MinIO: "
                   "https://ENDPOINT/BUCKET[/PREFIX], keys in COULOMB_S3_KEY and COULOMB_S3_SECRET), read by "
                   "everyone from --sites-url (the bucket's public address, or a CDN's in front of it)")
    p.add_argument("--sites-copy", metavar="DIR",
                   help="also keep every site as plain files in DIR/<name>/, updated as they change "
                        "(to look at them as a static host serves them)")
    p.add_argument("--sites-s3-region", default="auto", help="the bucket's region (default: auto, as R2 wants)")
    p.add_argument("--sites-spool", metavar="DIR", help="where writes to the bucket wait to be uploaded, in the "
                   "background (default: spool/ beside the store; 'none': straight to the bucket)")
    p.add_argument("--sites-cache-mb", type=int, default=16, help="the bucket's files read back most recently, "
                   "kept in memory (per worker), in MB (default: 16; 0: none)")
    p.add_argument("--metrics-listen", metavar="HOST:PORT", help="serve timings and counts here (/metrics, in "
                   "Prometheus's format; /stats, as text): keep it to this machine or a private network")
    p.add_argument("--cdn", metavar="SPEC", help="a CDN in front of the sites that this server purges as they "
                   "change, so it keeps them until then: cloudflare:ZONE_ID or bunny (its API token in "
                   "COULOMB_CDN_TOKEN)")
    g = p.add_argument_group("platform push (the push role wakes phones through Apple's and Google's services; "
                             "browsers through Web Push, always on)")
    g.add_argument("--apns-key", metavar="FILE", help="an APNs auth key (.p8), with --apns-key-id, --apns-team "
                                                    "and --apns-topic")
    g.add_argument("--apns-key-id", help="... its key id")
    g.add_argument("--apns-team", help="... the developer team id")
    g.add_argument("--apns-topic", help="... the app's bundle id")
    g.add_argument("--fcm-account", metavar="FILE", help="a Firebase service account's key (JSON)")
    g = p.add_argument_group("aggregation (the heads, query and cache roles: identities that consented, of these)")
    g.add_argument("--trust", action="append", default=[], metavar="ID=URL", help="cover this identity; repeatable")
    g.add_argument("--trust-seed", action="append", default=[], metavar="ID=URL",
                   help="... and whoever it publicly follows, to --trust-hops hops")
    g.add_argument("--trust-hops", type=int, default=1, metavar="K")
    g.add_argument("--trust-list", action="append", default=[], metavar="LIST=URL",
                   help="... and the identities on this list (its id, at its owner's location)")
    g.add_argument("--trust-local", action="store_true",
                   help="cover this server's own sites (with the host role; --dev includes it)")
    g.add_argument("--block", action="append", default=[], metavar="ID", help="never cover this identity")
    g.add_argument("--block-list", action="append", default=[], metavar="LIST=URL",
                   help="... nor anyone on this list")
    g.add_argument("--labeler", action="append", default=[], metavar="ID=URL",
                   help="follow this labeler: what it labels with a --drop-label value is dropped and refused")
    g.add_argument("--drop-label", action="append", default=[], metavar="VALUE",
                   help="a label value that drops (default: !takedown)")
    g.add_argument("--block-hash", action="append", default=[], metavar="HASH",
                   help="never cache this object (its id or hash, base32)")
    g.add_argument("--cache-media", action="store_true", help="the cache keeps media too (default: records only)")
    g.add_argument("--search", action="store_true",
                   help="the query service searches post text (a token index; the caps below bound its cost)")
    g.add_argument("--search-days", type=int, default=30, metavar="N", help="... of posts from the last N days")
    g.add_argument("--search-max-posts", type=int, default=1_000_000, metavar="N", help="... at most N (oldest leave)")
    g.add_argument("--search-max-mb", type=int, default=512, metavar="MB", help="... in at most MB of index")
    g.add_argument("--search-fetch", type=int, default=500, metavar="N",
                   help="... fetching at most N posts per check round from authors' sites")
    g.add_argument("--search-qps", type=float, default=20, metavar="N", help="... answering at most N searches a second")
    g.add_argument("--agg-dir", metavar="DIR", help="where aggregation keeps what it read (default: in memory; "
                                                    "DIR/aggregate with --dev)")
    _with_config(p, argv)
    a = p.parse_args(argv)
    if a.sites_s3 and not a.sites_url:
        p.error("--sites-s3 needs --sites-url: where readers reach the bucket")
    if a.sites_s3 and a.sites_listen:
        p.error("--sites-s3 serves the sites from the bucket: no --sites-listen")
    if not a.sites_s3 and bool(a.sites_url) != bool(a.sites_listen):
        p.error("--sites-url and --sites-listen go together")
    if a.sites_listen:
        try:
            _listen(a.sites_listen)
        except ValueError:
            p.error("--sites-listen is host:port, e.g. 127.0.0.1:8081")
    if a.dev:
        d = Path(a.dev)
        extra = [r for r in a.roles.split(",") if r.strip() in AGG_ROLES]
        a.key, a.store, a.open = str(d / "service.key"), f"sqlite:///{d / 'state.db'}", True
        a.roles = ",".join(["all", *extra])
        a.agg_dir = a.agg_dir or str(d / "aggregate")
        a.trust_local = True
        a.web = True
    a.public_url = public_url(a)
    return a


def _cdn(spec: str | None, background: bool = True):
    if not spec:
        return None
    from .cdn import Purges, from_spec

    try:
        return Purges(from_spec(spec), background)
    except ValueError as e:
        raise SystemExit(f"coulomb-serve: --cdn: {e}") from None


def public_url(a) -> str:
    if a.public_url:
        u = a.public_url
    else:
        scheme = "https" if a.tls_cert else "http"
        host = "localhost" if a.host in ("127.0.0.1", "0.0.0.0", "::") else a.host
        u = f"{scheme}://{host}:{a.port}/"
    return u if u.endswith("/") else u + "/"


def build(a) -> dict[str, Service]:
    from .ids import parse_identity
    from .loopback import LoopFetcher

    names = [r.strip() for r in a.roles.split(",") if r.strip()]
    roles = tuple(dict.fromkeys(x for r in names for x in ((*ROLES, "heads") if r == "all" else (r,))))
    tenants = []
    for t in a.tenant:
        iid, _, url = t.partition("=")
        tenants.append((parse_identity(iid), [url]))
    if a.dev:
        Path(a.dev).mkdir(parents=True, exist_ok=True)
    if a.store.startswith("sqlite:///"):  # (its folder, as for the key: a first run sets things up)
        Path(a.store[len("sqlite:///"):]).parent.mkdir(parents=True, exist_ok=True)
    kv = open_kv(a.store, now_ms)
    from . import upgrade
    from .backup import BackupError

    try:
        upgrade.check(upgrade.STEPS, upgrade.server_marker(kv))
    except (BackupError, upgrade.UpgradeError) as e:
        raise SystemExit(f"coulomb-serve: {e}") from None
    kv.put("server", "public_url", a.public_url.encode())  # (for `coulomb-serve invite` later)
    kv.put("server", "sites_url", (a.sites_url or "").encode())
    # (its own roles in-process, filled in below: reading this server's sites
    # never goes out through a proxy, and others only where `reachable` allows)
    fetcher, agg = LoopFetcher({}, a.public_url), None
    if any(r in AGG_ROLES for r in roles):
        from .aggregate import Aggregator, TrustedSet
        from .ids import unb32

        trusted = TrustedSet.parse(a.trust, a.trust_seed, a.trust_hops, a.trust_list, a.block,
                                   block_lists=a.block_list, labelers=a.labeler, drop=a.drop_label)
        if "host" in roles and not ({"query", "cache"} & set(roles)) and not (trusted.explicit or trusted.hops
                                                                               or trusted.lists):
            a.trust_local = True  # (the head relay alone, as "all" has it: this server's own sites)
        local = a.trust_local and "host" in roles
        if not (trusted.explicit or trusted.hops or trusted.lists or local):
            raise SystemExit("coulomb-serve: the aggregation roles need --trust, --trust-seed, --trust-list or "
                             "--trust-local")
        search = None
        if a.search:
            if "query" not in roles:
                raise SystemExit("coulomb-serve: --search goes with the query role")
            from .search import SearchIndex

            search = SearchIndex(Path(a.agg_dir) / "search.sqlite" if a.agg_dir else None, a.search_days,
                                 a.search_max_posts, a.search_max_mb, a.search_fetch, a.search_qps)
        agg = Aggregator(trusted, fetcher, a.agg_dir, cache_media=a.cache_media,
                         blocked_hashes=[unb32(h) for h in a.block_hash], search=search)
    bucket = sites_bucket(a.sites_s3, a.sites_s3_region) if a.sites_s3 else None
    bucket, cdn = spooled(kv, bucket, getattr(a, "sites_spool", None), a.store, _cdn(a.cdn), upload=True)
    platforms = platform_senders(a.apns_key and Path(a.apns_key).read_text(), a.apns_key_id, a.apns_team,
                                 a.apns_topic, a.fcm_account and Path(a.fcm_account).read_text())
    out = make_roles(server_key(a), kv, fetcher, roles, tenants, a.open, public_url=a.public_url, agg=agg,
                     quota=a.quota_mb * 1024 * 1024, open_signup=a.open_signup, sites_url=a.sites_url or None,
                     signups_hour=a.signups_hour, signups_source_day=a.signups_source_day,
                     budget=a.budget_mb * 1024 * 1024 or None,
                     bucket=bucket, platforms=platforms, owners=_owners(a.owner), cdn=cdn,
                     copy=a.sites_copy, cache_bytes=getattr(a, "sites_cache_mb", 16) * 1024 * 1024)
    fetcher.roles = out
    if a.sites_copy and "/host" in out and a.worker_id in (None, "1"):  # (one worker of several does it)
        out["/host"].copy_all()
    if agg is not None and a.trust_local and "/host" in out:
        host = out["/host"]
        agg.trusted.local = lambda: [(s["iid"], [host.site_url(s["name"])]) for s in host.sites() if s["published"]]

        def changed(name: str):  # (a site here published: relayed now, not at the next round's check)
            site = host._site_of_name(name)
            if site is not None:
                agg.hint(site["iid"])
        host.on_change.append(changed)
    if agg is not None:
        agg.followers_min = max(0, getattr(a, "relay_followers", 1))  # (the web front end gives who's followed)
    return out


def spooled(kv, bucket, spool: str | None, store: str, cdn=None, upload: bool = True):
    """(bucket, cdn) as the host uses them: writes to the bucket through a spool on this disk
    (`coulomb.spool`), uploaded in the background (`upload`: by this process too, taking turns),
    and the CDN's purges after them. No bucket, or `spool` "none": as they are."""
    if bucket is None or spool == "none":
        return bucket, cdn
    from .spool import AfterUpload, Spool

    folder = spool or default_path(store, "spool") or "spool"

    def purge(kind, what):
        if cdn is not None:
            (cdn.urls if kind == "urls" else cdn.prefix)(what)

    s = Spool(kv, folder, bucket, upload=upload, purge=purge)
    if upload:
        s.cleanup()
    return s.view(), AfterUpload(s) if cdn is not None else None


def serve_metrics(kv, listen: tuple[str, int]):  # pragma: no cover -- a socket
    """/metrics (Prometheus's text format) and /stats (a summary) of every process's numbers."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from . import metrics

    class M(BaseHTTPRequestHandler):
        def do_GET(self):
            snap = metrics.read(kv, metrics.snapshot())
            if self.path.startswith("/metrics"):
                out, ctype = metrics.prometheus(snap).encode(), "text/plain; version=0.0.4"
            elif self.path.startswith("/stats"):
                out, ctype = metrics.summary(snap).encode(), "text/plain; charset=utf-8"
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(listen, M)
    threading.Thread(target=srv.serve_forever, name="metrics-listen", daemon=True).start()
    return srv


def _owners(texts) -> list[bytes]:
    from .ids import IdError, parse_identity

    try:
        return [parse_identity(t.strip()) for t in texts or []]
    except (IdError, ValueError) as e:
        raise SystemExit(f"coulomb-serve: --owner: {e}") from None


def invite_for(roles: dict[str, Service], public: str, name: str | None) -> str:
    """A new invite link (for a site called `name`, or any free name)."""
    host = roles["/host"]
    assert isinstance(host, Host)
    # (in the moderation log, as the operator's, where there is one)
    code = host.mod.invite(None, host, name, INVITE_TTL_MS) if host.mod is not None else host.invite(name)
    return invite_link(public, host.key.public, code, name)


def hosted_invite(roles: dict[str, Service], public: str, code: bytes, name: str | None) -> dict:
    """What `coulomb.host.resolve_invite` would give for an invite to this
    server, without asking it over the network (the web front end)."""
    host = roles["/host"]
    assert isinstance(host, Host)
    return {"url": public + "host/", "key": host.key.public, "code": code, "name": name, "sites": host.sites_url,
            "roles": {s.kind: public + path.strip("/") + "/" for path, s in roles.items()
                      if s.kind in ("inbox", "prekeys", "sequencer", "push")}}


def admin(argv) -> int:
    """(`_admin`; what it wrote to the bucket's spool is uploaded before it returns: by the
    running server's uploader, or, with none running, its own.)"""
    spools: list = []
    try:
        return _admin(argv, spools)
    finally:
        for s in spools:
            if not s.drain(120):
                print("coulomb-serve: some changes to the bucket are still waiting to be uploaded "
                      "(the server uploads them when it runs)")
            s.stop()


def _admin(argv, spools: list) -> int:
    """`coulomb-serve invite NAME`, `sites`, `drop NAME`, `mod ...` (on the server's store)."""
    import argparse

    p = argparse.ArgumentParser(prog="coulomb-serve " + argv[0])
    if argv[0] in ("invite", "drop"):
        p.add_argument("name", nargs="?" if argv[0] == "invite" else None)
    if argv[0] == "mod":
        p.add_argument("what", choices=["staff", "grant", "revoke", "act", "lift", "decisions", "reports", "log",
                                         "verify", "reindex", "purge-source", "unblock-source", "sources",
                                         "recount", "limits", "everyone", "head"])
        p.add_argument("args", nargs="*", help="grant ID ROLE | revoke ID | act ACTION SUBJECT | lift DECISION | "
                                               "purge-source SOURCE | unblock-source SOURCE | recount [SITE] | "
                                               "limits SITE | everyone [LIMIT VALUE]")
        p.add_argument("--block", action="store_true", help="purge-source: and take no reports from it")
        p.add_argument("--days", type=int, default=30, help="purge-source --block: for this long")
        p.add_argument("--reason", default="")
        p.add_argument("--preserve", action="store_true", help="act: keep sealed copies of what's withheld")
    p.add_argument("--dev", metavar="DIR")
    p.add_argument("--key")
    p.add_argument("--store", default="memory:")
    p.add_argument("--roles", default="all")
    p.add_argument("--sites-s3", metavar="URL", help="the sites' bucket, as the server's (drop and mod change it)")
    p.add_argument("--sites-s3-region", default="auto")
    p.add_argument("--sites-spool", metavar="DIR")
    p.add_argument("--config", metavar="FILE")
    _with_config(p, argv[1:])
    a = p.parse_args(argv[1:])
    if a.dev:
        a.key, a.store = str(Path(a.dev) / "service.key"), f"sqlite:///{Path(a.dev) / 'state.db'}"
    if a.store.startswith("memory"):
        print("give the server's --store (or --dev DIR): an in-memory server can't be reached from here")
        return 2
    kv = open_kv(a.store, now_ms)
    bucket = None
    if argv[0] in ("drop", "mod"):  # (they change the sites' files: where readers read them too)
        from .host import SiteFiles

        if a.sites_s3:  # (through the server's spool: in order with what it writes)
            bucket, _ = spooled(kv, sites_bucket(a.sites_s3, a.sites_s3_region), a.sites_spool, a.store)
            if hasattr(bucket, "spool"):
                spools.append(bucket.spool)
        elif SiteFiles(kv).in_bucket():
            print("this server's sites are in a bucket: give --sites-s3 (or the --config that has it), "
                  "with COULOMB_S3_KEY and COULOMB_S3_SECRET in the environment")
            return 2
    public = (kv.get("server", "public_url") or b"http://localhost:8080/").decode()
    roles = make_roles(server_key(a), kv, None, [r for r in (ROLES if a.roles == "all" else a.roles.split(",")) if r not in AGG_ROLES],
                       public_url=public, sites_url=(kv.get("server", "sites_url") or b"").decode() or None,
                       bucket=bucket)
    host = roles.get("/host")
    if not isinstance(host, Host):
        print("this server has no content host role")
        return 2
    if argv[0] == "invite":
        print(invite_for(roles, public, a.name))
    elif argv[0] == "sites":
        from .ids import b32

        for s in host.sites():
            print(f"{s['name']:20} {host.site_url(s['name'])}  {s['bytes'] // 1024} KB"
                  f"{'' if s['published'] else '  (nothing published yet)'}  {b32(s['iid'])[:16]}…")
    elif argv[0] == "drop":
        print("dropped" if host.drop(a.name) else "no such site")
    elif argv[0] == "mod":
        return _mod(host, a)
    return 0


def _mod(host: Host, a) -> int:
    """The operator's moderation commands (acting as nobody: the log says "operator")."""
    from .ids import identity_text, parse_identity
    from .moderation import ModerationError, parse_subject

    mod = host.mod
    try:
        if a.what == "staff":
            for s in mod.staff():
                print(f"{s['role']:10} {identity_text(s['iid'])}")
        elif a.what == "grant":
            mod.grant(None, parse_identity(a.args[0]), a.args[1], a.reason)
        elif a.what == "revoke":
            mod.grant(None, parse_identity(a.args[0]), None, a.reason)
        elif a.what == "act":
            kind, subject = parse_subject(a.args[1], host)
            print(mod.act(None, a.args[0], kind, subject, a.reason, preserve=a.preserve))
        elif a.what == "lift":
            mod.lift(None, a.args[0], a.reason)
        elif a.what == "decisions":
            for d in mod.decisions():
                print(f"{d['id']}  {d['action']:9} {d['kind']:8} {d['subject'].hex()[:24]}…  {d['reason'][:60]}")
        elif a.what == "reports":
            for r in mod.reports():
                print(f"{r['id']}  {r['kind']:16} {r.get('source') or '-':32}  {r['text'][:60]}")
        elif a.what == "purge-source":
            print(f"{mod.purge_source(None, a.args[0], a.reason, block=a.block, days=a.days)} reports deleted")
        elif a.what == "unblock-source":
            mod.unblock_source(None, a.args[0], a.reason)
        elif a.what == "sources":
            for b in mod.blocked_sources():
                print(f"{b['source']}  blocked until {b['until']}  {b['reason'][:60]}")
        elif a.what == "log":
            for e in mod.log(newest=True, limit=50):
                who = identity_text(e["by"]) if e["by"] else "operator"
                print(f"{e['seq']:6}  {e['what']:14} {who[:20]}  {e['reason'][:60]}")
        elif a.what == "verify":
            ok, n = mod.verify_log()
            print(f"{n} entries: " + ("intact" if ok else "BROKEN (altered, or out of order)"))
            return 0 if ok else 1
        elif a.what == "head":
            h = mod.head()
            print(f"{h['seq']} entries, head {h['acc'].hex()}")
        elif a.what == "reindex":
            print(f"{host.reindex()} files indexed, {mod.index_log()} log entries")
        elif a.what == "recount":
            for name, was, now in host.recount(a.args[0] if a.args else None):
                print(f"{name:20} {was // 1024:>10} KB -> {now // 1024} KB")
        elif a.what == "limits":
            from . import limits as lim

            got = host._site_of_name(a.args[0])
            if got is None:
                raise ValueError(f"no site {a.args[0]}")
            for k, (v, src) in mod.limits.explain(got["iid"]).items():
                print(f"{k:16} {lim.show(mod.limits.attr(k), v):12} ({src})")
        elif a.what == "everyone":
            from . import limits as lim

            g = mod.limits.group(lim.EVERYONE)
            if a.args:
                attr = mod.limits.attr(a.args[0])
                attrs = {**g["attrs"], attr.name: lim.parse(attr, " ".join(a.args[1:]))}
                mod.limits.edit_group(None, lim.EVERYONE, None, attrs, a.reason)
                g = mod.limits.group(lim.EVERYONE)
            for k, attr in mod.limits.attrs.items():
                v = g["attrs"].get(k)
                print(f"{k:16} {lim.show(attr, v) if v is not None else '(default: ' + lim.show(attr, attr.default) + ')'}")
    except (ModerationError, IndexError, ValueError) as e:
        print(f"coulomb-serve mod: {e or 'missing arguments'}")
        return 2
    return 0


def stats(argv) -> int:
    """`coulomb-serve stats`: the running server's timings and counts (every process's, as
    they write them to its store every few seconds: `coulomb.metrics`)."""
    import argparse

    from . import metrics

    p = argparse.ArgumentParser(prog="coulomb-serve stats")
    p.add_argument("--dev", metavar="DIR")
    p.add_argument("--store", default="memory:")
    p.add_argument("--prometheus", action="store_true", help="in Prometheus's text format")
    p.add_argument("--config", metavar="FILE")
    _with_config(p, argv[1:])
    a = p.parse_args(argv[1:])
    if a.dev:
        a.store = f"sqlite:///{Path(a.dev) / 'state.db'}"
    if a.store.startswith("memory"):
        print("give the server's --store (or --dev DIR, or --config)")
        return 2
    snap = metrics.read(open_kv(a.store, now_ms))
    if not snap["processes"]:
        print("no numbers: is the server running? (each process writes them every few seconds)")
        return 1
    print(metrics.prometheus(snap) if a.prometheus else
          f"{snap['processes']} process(es), since each started\n\n" + metrics.summary(snap))
    return 0


def data(argv) -> int:
    """`coulomb-serve backup FILE`, `restore FILE`, `export-archives DIR` (a stopped server's data: coulomb.backup)."""
    import argparse

    from . import __version__
    from .backup import BackupError, Lock, backup, parts, restore

    p = argparse.ArgumentParser(prog="coulomb-serve " + argv[0])
    p.add_argument("file" if argv[0] != "export-archives" else "dir",
                   help={"backup": "the backup to write (a .tar.gz, never over a file)",
                         "restore": "the backup to restore (into a new place)",
                         "export-archives": "a folder for one file per account (NAME.account)"}[argv[0]])
    p.add_argument("--dev", metavar="DIR")
    p.add_argument("--key")
    p.add_argument("--store", default="memory:")
    p.add_argument("--web-dir", metavar="DIR")
    if argv[0] == "export-archives":
        p.add_argument("--name", action="append", default=[], help="only these accounts (repeatable)")
    if argv[0] == "backup":
        p.add_argument("--live", action="store_true",
                       help="while the server runs (nothing waits but a moment's writes: coulomb.backup)")
        p.add_argument("--deep", action="store_true", help="with every site's files from the bucket, too")
    p.add_argument("--sites-s3", metavar="URL", help="the sites' bucket (as the server's; restore: where they go)")
    p.add_argument("--sites-s3-region", default="auto")
    p.add_argument("--sites-spool", metavar="DIR", help="the server's spool (default: spool/ beside the store)")
    p.add_argument("--config", metavar="FILE", help="the server's config file (its key, store and web folder)")
    _with_config(p, argv[1:])
    a = p.parse_args(argv[1:])
    if a.dev:
        d = Path(a.dev)
        a.key, a.store, a.web_dir = str(d / "service.key"), f"sqlite:///{d / 'state.db'}", str(d / "web")
    a.key = a.key or default_path(a.store, "service.key")
    if not a.web_dir and argv[0] != "restore":  # (the server's own default, if it has accounts there)
        default = default_path(a.store, "web-accounts")
        a.web_dir = default if default and Path(default).is_dir() else None
    try:
        if not a.key:
            raise BackupError("give the server's --dev DIR (or --key, --store and --web-dir)")
        spool_dir = None if a.sites_spool == "none" else a.sites_spool or default_path(a.store, "spool")
        where = parts(a.key, a.store, a.web_dir,
                      spool_dir if argv[0] == "restore" or (spool_dir and Path(spool_dir).is_dir()) else None)
        bucket = sites_bucket(a.sites_s3, a.sites_s3_region) if a.sites_s3 else None
        if argv[0] == "restore":
            got = restore(Path(a.file), where, bucket)
            print(f"restored a backup from {got.get('by')} into {', '.join(str(v) for v in where.values())}"
                  + (f" (sites' files: {bucket.name})" if got.get("deep") and bucket else ""))
            print("note: devices moved on since the backup (web accounts' message keys, groups' epochs "
                  "on the sequencer): see deploy/README.md, What a restore rewinds", file=sys.stderr)
            return 0
        if argv[0] == "backup" and a.deep and bucket is None:
            raise BackupError("--deep copies the sites' bucket: give --sites-s3 (or the --config that has it)")

        def sites():
            from .host import SiteFiles
            from .kv import open_kv

            kv = open_kv(a.store, now_ms)  # (the bucket as the server sees it: what its spool holds first)
            return SiteFiles(kv, spooled(kv, bucket, spool_dir or "none", a.store, upload=False)[0])

        if argv[0] == "backup":
            how = ", ".join(x for x, on in (("live", a.live), ("deep", a.deep)) if on)
            with contextlib.nullcontext() if a.live else Lock(a.key).take(argv[0]):
                got = backup(where, Path(a.file), f"coulomb {__version__}", live=a.live,
                             sites=sites() if a.live or a.deep else None, deep=a.deep)
            print(f"wrote {a.file}: {got['files']} files" + (f" ({how})" if how else ""))
            return 0
        with Lock(a.key).take(argv[0]):
            from coulomb_app.archive import keyless

            web = Path(a.web_dir or "")
            out = Path(a.dir)
            out.mkdir(parents=True, exist_ok=True, mode=0o700)
            names = a.name or sorted(x.name for x in web.iterdir() if x.is_dir() and not x.name.startswith("_"))
            home = sites().of
            for name in names:
                dest = out / f"{name}.account"
                fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(keyless(web / name, name, home))
                print(f"wrote {dest}")
            return 0
    except (BackupError, OSError, ValueError) as e:
        print(f"coulomb-serve {argv[0]}: {e}")
        return 1


def upgrade_at_start(a):
    """(A server starting, holding its lock: not a worker.) The pending expand steps
    (coulomb.upgrade.at_start). Nothing for a store in memory: it starts new."""
    if a.store in ("memory:", "none", ""):
        return
    from . import upgrade
    from .backup import BackupError

    if a.store.startswith("sqlite:///"):
        Path(a.store[len("sqlite:///"):]).parent.mkdir(parents=True, exist_ok=True)
    kv = open_kv(a.store, now_ms)
    try:
        upgrade.at_start(upgrade.ServerContext(kv, a.store, a.key or default_path(a.store, "service.key"),
                                               web_dir(a) if a.web else None))
    except (BackupError, upgrade.UpgradeError) as e:
        raise SystemExit(f"coulomb-serve: {e}") from None


def upgrade_cmd(argv) -> int:
    """`coulomb-serve upgrade`: run the upgrade steps a stopped server's data is
    waiting for (coulomb.upgrade). The deploy runs it with the new release
    before switching to it (deploy/, coulomb-switch)."""
    import argparse
    import json

    from . import upgrade
    from .backup import BackupError, Lock
    from .kv import MemoryKV as KVMemory

    p = argparse.ArgumentParser(prog="coulomb-serve upgrade", description=upgrade_cmd.__doc__.split("\n\n")[0])
    p.add_argument("--config", metavar="FILE", help="the server's config file (its key, store and web folder)")
    p.add_argument("--dev", metavar="DIR")
    p.add_argument("--key")
    p.add_argument("--store", default="memory:")
    p.add_argument("--web-dir", metavar="DIR")
    p.add_argument("--keep-readable-by", type=int, metavar="LEVEL",
                   help="leave the data readable by a release at this code level (the one in the other slot): "
                        "contract steps that would stop it wait (default: every step runs)")
    p.add_argument("--served-by", type=int, metavar="LEVEL",
                   help="a release at this code level has served the data since the steps ran (or is about to): "
                        "steps above it run again")
    p.add_argument("--for", dest="budget", type=float, metavar="SECONDS",
                   help="stop between batches after this long (run it again to go on)")
    p.add_argument("--code-level", action="store_true", help="print this release's code level and stop")
    p.add_argument("--trial", action="store_true",
                   help="run the server's steps on a copy of its store, while it runs, and change nothing: "
                        "what would fail fails here, and how long they take is how long the server would stop")
    p.add_argument("--status", action="store_true", help="print where the data is, as JSON, and change nothing "
                                                         "(with --served-by: note that, too)")
    _with_config(p, argv[1:])
    a = p.parse_args(argv[1:])
    if a.code_level:
        print(upgrade.STEPS.level)
        return 0
    if a.dev:
        d = Path(a.dev)
        a.key, a.store, a.web_dir = str(d / "service.key"), f"sqlite:///{d / 'state.db'}", str(d / "web")
    if a.store in ("memory:", "none", ""):
        print("coulomb-serve upgrade: give the server's --config (or --dev DIR, or --store)")
        return 2
    if a.store.startswith("sqlite:///") and not Path(a.store[len("sqlite:///"):]).exists():
        if a.status:
            print(json.dumps({**upgrade.status(upgrade.STEPS, upgrade.KVMarker(KVMemory(now_ms))), "new": True}))
        else:
            print("coulomb-serve upgrade: no data there yet (a new server starts at this release's level)")
        return 0
    a.key = a.key or default_path(a.store, "service.key")
    if not a.web_dir:
        default = default_path(a.store, "web-accounts")
        a.web_dir = default if default and Path(default).is_dir() else None
    kv = open_kv(a.store, now_ms)
    try:
        marker = upgrade.server_marker(kv)
        if a.trial:
            return _upgrade_trial(a, kv)
        if a.status:
            if a.served_by is not None:
                with Lock(a.key).take("upgrade"):
                    m = marker.load()
                    upgrade.mark_served(m, a.served_by)
                    m["history"] = (m["history"] + [[now_ms(), a.served_by]])[-upgrade.HISTORY_MAX:]
                    marker.save(m)
            print(json.dumps(upgrade.status(upgrade.STEPS, marker)))
            return 0
        with Lock(a.key).take("upgrade"):
            got = upgrade.run(upgrade.STEPS, upgrade.SERVER, upgrade.ServerContext(kv, a.store, a.key, a.web_dir),
                              marker, keep_readable_by=a.keep_readable_by, served_by=a.served_by,
                              budget_s=a.budget)
    except (BackupError, upgrade.UpgradeError) as e:
        print(f"coulomb-serve upgrade: {e}")
        return 1
    print(f"upgrade: level {got['level']}: ran {len(got['ran'])} step(s)"
          + (f", {len(got['deferred'])} waiting" if got["deferred"] else "")
          + ("" if got["finished"] else " (stopped for now: run it again to go on)"))
    return 0 if got["finished"] else 3


def _upgrade_trial(a, kv) -> int:
    """`coulomb-serve upgrade --trial`: the server's steps, on a moment's copy
    of its SQLite store (SQLite's backup, as `backup --live` makes), in a
    folder beside it that's removed after. Nothing is sent anywhere and no
    account is opened: account steps run at each sign-in, and can't be tried."""
    import shutil
    import sqlite3

    from . import upgrade

    if not a.store.startswith("sqlite:///"):
        print("coulomb-serve upgrade --trial: only a SQLite store can be copied for a trial")
        return 2
    src = Path(a.store[len("sqlite:///"):])
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix=".upgrade-trial-", dir=src.parent) as tmp:
        copy = Path(tmp) / src.name
        with contextlib.closing(sqlite3.connect(src, timeout=30)) as s, \
                contextlib.closing(sqlite3.connect(copy)) as d:
            s.backup(d)
        key = None
        if a.key and Path(a.key).is_file():
            key = str(Path(tmp) / Path(a.key).name)
            shutil.copyfile(a.key, key)
        url = f"sqlite:///{copy}"
        trial = open_kv(url, now_ms)
        try:
            marker = upgrade.KVMarker(trial)
            got = upgrade.run(upgrade.STEPS, upgrade.SERVER, upgrade.ServerContext(trial, url, key, None), marker,
                              keep_readable_by=a.keep_readable_by, served_by=a.served_by,
                              log=lambda s: print("trial: " + s))
            upgrade.check(upgrade.STEPS, marker)
        except Exception as e:  # (a step's own failure: whatever it raises)
            print(f"coulomb-serve upgrade --trial: failed on the copy, after {time.monotonic() - started:.0f} s: "
                  f"{type(e).__name__}: {e}")
            return 1
        finally:
            close = getattr(trial, "close", None)
            if close:
                close()
    print(f"trial: level {got['level']}: ran {len(got['ran'])} step(s) on a copy in "
          f"{time.monotonic() - started:.0f} s" + (f", {len(got['deferred'])} waiting" if got["deferred"] else "")
          + "; the store is as it was")
    return 0


_HELD: list = []  # (the running server's lock: released when the process ends)
BIG_BODY = 1024 * 1024  # a request body past this (an upload) waits its turn: ...
BIG_AT_ONCE = 4  # ... this many at once (each is held whole in memory, with its files)
BIG_WAIT_S = 60  # (then: 503, try again)
_BIG = threading.BoundedSemaphore(BIG_AT_ONCE)
FILES_WANTED = 65536  # open files a server asks for (each loaded account keeps about ten open)
ARENAS = 2  # glibc's malloc arenas: by default one per busy thread, and a server has many
MMAP_AT = 256 * 1024  # glibc: blocks this big or bigger mapped on their own, and given back when freed


def tune_process():  # pragma: no cover -- the process's own limits
    """What a long-running server needs from its process, whatever started it: the
    soft open-file limit raised (often 1,024: about 100 loaded accounts) as far as the
    hard limit allows, and on glibc, few malloc arenas (a thread per account each
    keeping its own arena costs about 1 MB an account) and big blocks mapped on their own
    at a fixed size (glibc otherwise raises that size after each big block is freed, and
    an uploaded image's buffers then stay in the heap: 3 accounts posting 4 photos each
    kept 112 MB, against 75 MB this way)."""
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = FILES_WANTED if hard == resource.RLIM_INFINITY else min(FILES_WANTED, hard)
        if soft != resource.RLIM_INFINITY and soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    except (ImportError, ValueError, OSError):
        pass
    try:
        import ctypes
        import ctypes.util

        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6")
        libc.mallopt(-8, ARENAS)  # (M_ARENA_MAX; not glibc: no such function, or ignored)
        libc.mallopt(-3, MMAP_AT)  # (M_MMAP_THRESHOLD: setting it stops glibc moving it)
    except (OSError, AttributeError):
        pass


def check_log(argv) -> int:
    """`coulomb-serve check-log URL FILE`: check another server's moderation log still extends
    the head kept in FILE (its first run keeps one), and keep the new one. Run it now and then:
    a log rewritten since is reported, with both signed heads as the evidence."""
    import argparse
    import json

    from .codec import decode, encode
    from .ids import unb32
    from .moderation import ModerationError, check_head
    from .services import ServiceError, call
    from .transport import FetchError, public_fetch

    p = argparse.ArgumentParser(prog="coulomb-serve check-log")
    p.add_argument("url", help="the server's address (https://...)")
    p.add_argument("file", help="where its head is kept between runs")
    a = p.parse_args(argv[1:])
    base = a.url.rstrip("/") + "/"
    try:
        status, _h, body = public_fetch("GET", base + WELL_KNOWN.lstrip("/"), {}, None)
        info = json.loads(body) if status == 200 else None
        if not info or not info.get("roles", {}).get("host"):
            print(f"{base}: no host there")
            return 2
        svc = {"url": info["roles"]["host"], "key": unb32(info["key"])}

        def net(url, data):
            st, _hh, out = public_fetch("POST", url, {"Content-Type": "application/cbor"}, data)
            if st != 200:
                raise FetchError(f"{url}: HTTP {st}")
            return out

        new = call(net, svc, "log_head")
        if new is None:
            print(f"{base}: keeps no moderation log")
            return 2
        path = Path(a.file)
        kept = decode(path.read_bytes()) if path.exists() else None
        if kept is not None and kept.get("key") != svc["key"]:
            print(f"{base}: its key changed since the head kept (a new server, or a different one)")
            return 1
        got = check_head(svc["key"], new, kept and kept["head"],
                         lambda after: call(net, svc, "log_hashes", {"after": after}))
    except ModerationError as e:
        print(f"{base}: {e}")
        return 1
    except (FetchError, ServiceError, OSError, ValueError, KeyError) as e:
        print(f"{base}: couldn't check: {e}")
        return 2
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(encode({"key": svc["key"], "head": got, "url": base}))
    tmp.replace(path)
    print(f"{base}: {got['seq']} entries" + (f", extending the {kept['head']['seq']} kept" if kept else ", kept"))
    return 0


def main(argv=None):  # pragma: no cover -- a server entry point
    import sys

    from .ids import b32

    argv = sys.argv[1:] if argv is None else argv
    tune_process()
    if argv and argv[0] in ("invite", "sites", "drop", "mod"):
        raise SystemExit(admin(argv))
    if argv and argv[0] in ("backup", "restore", "export-archives"):
        raise SystemExit(data(argv))
    if argv and argv[0] == "stats":
        raise SystemExit(stats(argv))
    if argv and argv[0] == "check-log":
        raise SystemExit(check_log(argv))
    if argv and argv[0] == "upgrade":
        raise SystemExit(upgrade_cmd(argv))
    a = parse_args(argv)
    if a.check_config:
        raise SystemExit(check_config(a))
    if a.workers and not a.worker_id:  # (a worker reads the same config: it doesn't start workers of its own)
        raise SystemExit(supervise(a, argv))
    key_path = a.key or default_path(a.store, "service.key")
    if key_path and not a.worker_id:  # (held while it runs: backup and restore wait for a stopped server)
        from .backup import BackupError, Lock

        try:
            _HELD.append(Lock(key_path).take())
        except BackupError:
            raise SystemExit("coulomb-serve: another server is running on this data") from None
    if not a.worker_id:
        upgrade_at_start(a)
    roles = build(a)
    key = next(iter(roles.values())).key
    print(f"service key: {b32(key.public)}", flush=True)
    from . import metrics

    kv0 = next(iter(roles.values())).kv
    metrics.publish_to(kv0, f"{a.worker_id or 'server'}-{os.getpid()}")
    if a.metrics_listen and not a.worker_id:
        serve_metrics(kv0, _listen(a.metrics_listen))
        print(f"  {'metrics':10} http://{a.metrics_listen}/metrics", flush=True)
    for path, svc in roles.items():
        print(f"  {svc.kind:10} {a.public_url}{path.strip('/')}/", flush=True)
    if "/host" in roles:
        print(f"  {'sites':10} {roles['/host'].sites_url}<name>/"
              + (f"  (listening on {a.sites_listen})" if a.sites_listen else ""), flush=True)
        for name in a.invite if a.worker_id in (None, "1") else ():
            print(f"\ninvite for {name}:\n{invite_for(roles, a.public_url, name)}",
                  flush=True)
    web, place = None, None
    if a.web:
        from coulomb_app.hosted import Web

        apps = a.web_apps if isinstance(a.web_apps, list) else [x.strip() for x in a.web_apps.split(",") if x.strip()]
        try:
            extra = {"pyodide": a.web_pyodide} if a.web_pyodide else {}
            if a.archive_opener:
                import shlex

                extra["archive_opener"] = shlex.split(a.archive_opener)
            if a.worker_id:  # (one of several: coulomb.placement)
                from .placement import Bus, Placement

                kv = roles["/host"].kv
                extra["placement"] = place = Placement(kv, a.worker_id, "unix:" + a.listen_unix,
                                                       Path(web_dir(a)) / "_owners",
                                                       sites="unix:" + a.sites_unix if a.sites_unix else None)
                extra["bus"] = Bus(kv, a.worker_id)
            from coulomb_app.hosted import PUBLISH_DELAY_S
            from coulomb_app.mail import from_config as mail_from_config

            web = Web(roles, a.public_url, web_dir(a), a.web_remember_days, apps=apps,
                      browser_device=bool(a.web_browser_device), publish_delay=PUBLISH_DELAY_S,
                      public_pages=bool(a.web_public), noindex=bool(a.web_noindex),
                      texts=dict(x.split("=", 1) for x in a.web_text or () if "=" in x), pages=a.web_pages,
                      security_contact=a.web_security_contact,
                      visitor_lookups=(a.web_visitor_lookups_minute, a.web_visitor_lookups_burst),
                      visitor_searches=(a.web_visitor_searches_minute, a.web_visitor_searches_burst),
                      unchecked=(a.web_unchecked_days, a.web_unchecked_posts, a.web_unchecked_gap_hours),
                      unchecked_staff_fades=bool(a.web_unchecked_staff_fades), standin=a.web_standin,
                      mailer=mail_from_config(a.mail_host, a.mail_from, a.mail_port, a.mail_user,
                                              a.mail_password_file),
                      email_wait_hours=a.mail_reset_wait_hours, standin_wait_days=a.web_standin_wait_days,
                      static_app=bool(a.web_static_app), **extra)
        except ValueError as e:
            raise SystemExit(f"coulomb-serve: --web-apps: {e}") from None
        print(f"\nin a browser (no app needed): {a.public_url}app/", flush=True)
    if a.worker_id and web is None:  # (a worker without a web front end: still one the router knows)
        from .placement import Placement

        place = Placement(roles[next(iter(roles))].kv, a.worker_id, "unix:" + a.listen_unix,
                          Path(a.listen_unix).parent, sites="unix:" + a.sites_unix if a.sites_unix else None)
        place.start()
    agg = next((s.agg for s in roles.values() if s.kind in AGG_ROLES), None)
    if agg is not None:
        if place is not None:  # (one of several workers: whichever holds it aggregates; the others send it there)
            AggHolder(place, agg).start()
        else:
            agg.start()
        print(f"\naggregating: {len(agg.trusted.explicit)} trusted, "
              f"{len(agg.trusted.hops['seeds']) if agg.trusted.hops else 0} seeds, {len(agg.trusted.lists)} lists "
              f"(identities that consented only)", flush=True)
    info = server_info(roles, a.public_url, a.open, web is not None)
    if web is not None and web.text.links():  # (the server's own pages: its rules, terms and so on)
        info["pages"] = web.text.links()
    print(f"what it offers: {a.public_url}{WELL_KNOWN.lstrip('/')}", flush=True)
    if a.dev:
        print(f"\ndev server: everything is in {a.dev} (delete it to start over). More invites:\n"
              f"  coulomb-serve invite NAME --dev {a.dev}", flush=True)
    serve(roles, a.host, a.port, (a.tls_cert, a.tls_key) if a.tls_cert else None, web, info,
          _listen(a.sites_listen) if a.sites_listen and not a.worker_id else None,
          a.trust_proxy or bool(a.worker_id), a.listen_unix, a.sites_unix)


def check_config(a) -> int | str:
    """--check-config: what parse_args doesn't check already (it stopped on a bad file)."""
    problem = settings_problem(a)
    if problem:
        return problem
    print("coulomb-serve: the settings are usable", flush=True)
    return 0


def settings_problem(a) -> str | None:
    """Why a server with these arguments would stop at once (checked before any starts:
    --check-config, and --workers before its workers, which would otherwise stop again and again)."""
    if a.workers and (problem := _workers_problem(a)):
        return problem
    try:
        _owners(a.owner)
        if a.sites_s3:
            sites_bucket(a.sites_s3, a.sites_s3_region)
    except SystemExit as e:
        return str(e.code)
    if a.archive_opener:
        import shlex

        try:
            shlex.split(a.archive_opener)
        except ValueError as e:
            return f"coulomb-serve: archive_opener: {e}"
    return None


AGG_HELD = "~aggregate"  # (the aggregation roles' placement name: no account's, which has no "~")
AGG_PATHS = ("/heads", "/query", "/cache", "/c/")  # (what the router sends to the worker that holds them)


class AggHolder:
    """With --workers: the aggregation roles keep their state in one process, so one worker
    holds them (`placement`, as it holds an account) and runs them; the others answer their
    requests 421 with the holder (`elsewhere`), which the router follows. Whichever worker
    claims it after the holder stops starts them there."""

    def __init__(self, place, agg):
        self.place, self.agg, self.held = place, agg, False
        agg.gate = self

    def owner(self) -> str | None:
        from .placement import owner_of

        return owner_of(self.place.kv, AGG_HELD)

    def tick(self) -> bool:
        from .placement import NotOwner

        if not self.held:
            try:
                self.place.claim(AGG_HELD)
            except NotOwner:
                return False
            self.held = True
            self.agg.start()
            print(f"coulomb-serve: worker {self.place.worker} aggregates", flush=True)
        return True

    def start(self):
        import threading

        from .placement import BEAT_S

        def loop():
            while True:
                try:
                    self.tick()
                except Exception as e:  # noqa: BLE001 -- the next beat tries again
                    print(f"coulomb-serve: aggregation: {e}", flush=True)
                time.sleep(BEAT_S)

        self.tick()
        threading.Thread(target=loop, name="aggregate-holder", daemon=True).start()


def _agg_elsewhere(roles: dict, path: str):
    """An aggregation request to a worker that doesn't hold them: 421, and who does."""
    if not path.startswith(AGG_PATHS):
        return None
    svc = roles.get("/cache") if path.startswith("/c/") else roles.get("/" + path.strip("/"))
    gate = getattr(getattr(svc, "agg", None), "gate", None)
    if gate is None or gate.held:
        return None
    from .placement import OWNER_HEADER

    return 421, {"Content-Type": "text/plain", OWNER_HEADER: gate.owner() or ""}, b"held elsewhere"


def _workers_problem(a) -> str | None:
    if not a.store.startswith(("sqlite:///", "postgres://", "postgresql://")):
        return "coulomb-serve: --workers needs a store they share on disk: --store sqlite:///... (or --dev)"
    if not 1 <= a.workers <= 64:
        return "coulomb-serve: --workers is 1 to 64"
    return None


def supervise(a, argv: list[str]) -> int:  # pragma: no cover -- processes
    """--workers N: the router here, and N workers (this same command, each
    with --worker-id), started again if one stops. See coulomb.placement."""
    import asyncio
    import signal
    import subprocess
    import sys
    import tempfile
    import threading
    import time

    from .router import Router, run

    if problem := settings_problem(a):
        return problem
    key_path = a.key or default_path(a.store, "service.key")
    if key_path:
        from .backup import BackupError, Lock

        try:
            _HELD.append(Lock(key_path).take())
        except BackupError:
            return "coulomb-serve: another server is running on this data"
    if a.store.startswith("sqlite:///"):
        Path(a.store[len("sqlite:///"):]).parent.mkdir(parents=True, exist_ok=True)
    upgrade_at_start(a)  # (before any worker opens the data)
    run_dir = Path(tempfile.mkdtemp(prefix="coulomb-"))
    if len(str(run_dir)) > 80:  # (a socket's path is short: about 100 bytes)
        run_dir.rmdir()
        run_dir = Path(tempfile.mkdtemp(prefix="coulomb-", dir="/tmp"))
    own = []  # (this command's arguments, without --workers)
    skip = False
    for x in argv:
        if skip:
            skip = False
        elif x == "--workers":
            skip = True
        elif not x.startswith("--workers="):
            own.append(x)

    def command(i: int) -> list[str]:
        extra = ["--worker-id", str(i), "--listen-unix", str(run_dir / f"{i}.sock")]
        if a.sites_listen:
            extra += ["--sites-unix", str(run_dir / f"{i}-sites.sock")]
        return [sys.executable, "-m", "coulomb.serve", *own, *extra]

    stopping = threading.Event()
    procs: dict[int, subprocess.Popen] = {i: subprocess.Popen(command(i)) for i in range(1, a.workers + 1)}
    started = dict.fromkeys(procs, time.monotonic())
    early: dict[int, int] = dict.fromkeys(procs, 0)  # (stops in a row soon after starting)
    gave_up: list[str] = []

    def keep():
        while not stopping.wait(1):
            for i, p in list(procs.items()):
                if p.poll() is not None and not stopping.is_set():
                    early[i] = early[i] + 1 if time.monotonic() - started[i] < EARLY_S else 0
                    if early[i] >= EARLY_STOPS:  # (it can't start: starting it again won't help)
                        gave_up.append(f"coulomb-serve: worker {i} stopped {early[i]} times as it started "
                                       f"({p.returncode}): see above")
                        os.kill(os.getpid(), signal.SIGTERM)
                        return
                    print(f"coulomb-serve: worker {i} stopped ({p.returncode}): starting it again", flush=True)
                    time.sleep(1)
                    procs[i], started[i] = subprocess.Popen(command(i)), time.monotonic()

    threading.Thread(target=keep, daemon=True).start()

    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    print(f"coulomb-serve: {a.workers} workers behind a router on {a.host}:{a.port}", flush=True)
    router = Router(open_kv(a.store, now_ms), trust_proxy=a.trust_proxy)
    if a.metrics_listen:  # (every worker's numbers, as they write them to the store)
        serve_metrics(router.kv, _listen(a.metrics_listen))
    try:
        asyncio.run(run(router, (a.host, a.port), _listen(a.sites_listen) if a.sites_listen else None,
                        (a.tls_cert, a.tls_key) if a.tls_cert else None))
    except KeyboardInterrupt:
        pass
    finally:
        stopping.set()
        for p in procs.values():
            p.terminate()
        for p in procs.values():
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()
        import shutil

        shutil.rmtree(run_dir, ignore_errors=True)
    return gave_up[0] if gave_up else 0


EARLY_S = 15  # a worker that stops this soon after starting, ...
EARLY_STOPS = 3  # ... this many times in a row, can't start: the whole server stops (its manager says so)

if __name__ == "__main__":  # pragma: no cover
    main()
