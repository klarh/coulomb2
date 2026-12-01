"""One program for the live services, with chosen roles (design C.L.2).

    python -m coulomb.serve --roles push,witness                     # keeps nothing lasting
    python -m coulomb.serve --roles inbox,prekeys,sequencer \\
        --store sqlite:///srv/coulomb.db --open                       # one small server
    python -m coulomb.serve --roles all --store postgres://… --open   # several processes, one database

Each role answers at its own path: POST /inbox, /prekeys, /sequencer,
/witness, /push. An identity lists, e.g., {"kind": "inbox", "url":
"https://svc.example/inbox/", "key": …}. All roles sign with the server's one
key. Inbox and prekeys serve many identities: with --open, any identity
whose authority lists the service enrolls itself (its devices do it on
first use); --tenant ID=URL adds one by hand (and, without --open, only
those are served).

Everything here is optional: an identity on static hosting alone has
messages, groups and everything else (C.L). The services add guarantees
and speed. Put the server behind TLS. `wsgi_app(roles)` serves the same
roles from any WSGI host.
"""

from __future__ import annotations

import os
from pathlib import Path

from .crypto import SigningKey
from .kv import KV, open_kv
from .services import (
    MAX_REQUEST,
    Inbox,
    Prekeys,
    Push,
    Sequencer,
    Service,
    Witness,
    now_ms,
)

ROLES = ("inbox", "prekeys", "sequencer", "witness", "push")


def make_roles(key: SigningKey, kv: KV, fetcher, roles=ROLES, tenants=(), open: bool = False,
               clock=now_ms, net=None) -> dict[str, Service]:
    """{path: service} for the chosen roles, sharing one store and key."""
    out: dict[str, Service] = {}
    for r in roles:
        if r == "inbox":
            out["/inbox"] = Inbox(key, fetcher, kv, clock, tenants=tenants, open=open, net=net)
        elif r == "prekeys":
            out["/prekeys"] = Prekeys(key, fetcher, kv, clock, tenants=tenants, open=open, net=net)
        elif r == "sequencer":
            out["/sequencer"] = Sequencer(key, kv, clock, net)
        elif r == "witness":
            out["/witness"] = Witness(key, fetcher, kv, clock)
        elif r == "push":
            out["/push"] = Push(key, kv, clock, net)
        else:
            raise ValueError(f"unknown role {r!r} (roles: {', '.join(ROLES)})")
    return out


def dispatch(roles: dict[str, Service], path: str, body: bytes) -> tuple[int, bytes]:
    svc = roles.get("/" + path.strip("/").split("?")[0])
    if svc is None:
        return 404, b""
    if len(body) > MAX_REQUEST:
        return 413, b""
    return 200, svc.handle(body)


def wsgi_app(roles: dict[str, Service]):
    """A WSGI application serving `roles` (POST only)."""
    def app(environ, start_response):
        if environ.get("REQUEST_METHOD") != "POST":
            start_response("405 Method Not Allowed", [("Allow", "POST")])
            return [b""]
        n = int(environ.get("CONTENT_LENGTH") or 0)
        if n > MAX_REQUEST:
            start_response("413 Payload Too Large", [])
            return [b""]
        status, out = dispatch(roles, environ.get("PATH_INFO", ""), environ["wsgi.input"].read(n))
        start_response({200: "200 OK", 404: "404 Not Found", 413: "413 Payload Too Large"}[status],
                       [("Content-Type", "application/cbor"), ("Content-Length", str(len(out)))])
        return [out]

    return app


def serve(roles: dict[str, Service], host: str = "127.0.0.1", port: int = 8080):  # pragma: no cover -- a socket
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_REQUEST:
                self.send_error(413)
                return
            status, out = dispatch(roles, self.path, self.rfile.read(n))
            if status != 200:
                self.send_error(status)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/cbor")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *a):
            pass

    ThreadingHTTPServer((host, port), H).serve_forever()


def load_key(path: str) -> SigningKey:
    kp = Path(path)
    if not kp.exists():
        kp.write_bytes(os.urandom(32))
        kp.chmod(0o600)
    return SigningKey(kp.read_bytes())


def parse_args(argv=None):
    import argparse

    p = argparse.ArgumentParser(prog="coulomb.serve", description=__doc__.split("\n\n")[0])
    p.add_argument("--roles", default="all", help="comma-separated: " + ", ".join(ROLES) + ", or all")
    p.add_argument("--key", default="service.key", help="the server's signing key (created if missing)")
    p.add_argument("--store", default="memory:", help='"memory:", "sqlite:///path" or "postgres://…"')
    p.add_argument("--open", action="store_true", help="any identity listing this server may enroll")
    p.add_argument("--tenant", action="append", default=[], metavar="ID=URL",
                   help="serve this identity (found at URL); repeatable")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    return p.parse_args(argv)


def build(a) -> dict[str, Service]:
    from .ids import parse_identity
    from .transport import HttpFetcher

    roles = ROLES if a.roles == "all" else tuple(r.strip() for r in a.roles.split(",") if r.strip())
    tenants = []
    for t in a.tenant:
        iid, _, url = t.partition("=")
        tenants.append((parse_identity(iid), [url]))
    return make_roles(load_key(a.key), open_kv(a.store, now_ms), HttpFetcher(), roles, tenants, a.open)


def main(argv=None):  # pragma: no cover -- a server entry point
    from .ids import b32

    a = parse_args(argv)
    roles = build(a)
    key = next(iter(roles.values())).key
    print(f"service key: {b32(key.public)}", flush=True)
    for path, svc in roles.items():
        print(f"  {svc.kind:10} http://{a.host}:{a.port}{path}/", flush=True)
    serve(roles, a.host, a.port)


if __name__ == "__main__":  # pragma: no cover
    main()
