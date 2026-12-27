"""The front of several worker processes (`coulomb-serve --workers N`, sharding
stage 1; see coulomb.placement): it takes the connections, sends a signed-in
account's requests to the worker that holds the account, and the rest to
any worker. Standard library only; asyncio, so a slow or silent client
holds nothing up, and it does no work per byte beyond copying.

Which worker: the session cookie is "<name>.<token>" (coulomb_app.hosted),
and the store says who holds <name> (placement "a/<name>"). Nobody, or a
worker that's gone: a live worker at random, which takes the account when
it loads it. A worker asked for an account another holds answers 421 with
that worker's id (OWNER_HEADER); a request whose body was kept (up to
BUFFER_MAX) is sent there, once.

Workers speak HTTP/1.0: one request per connection, closed after the
response, so a connection here is one request too.
"""

from __future__ import annotations

import asyncio
import random

from .kv import KV
from .placement import OWNER_HEADER, live_workers, owner_of

HEAD_MAX = 64 * 1024
BUFFER_MAX = 1024 * 1024  # (a request body kept, to send again to another worker; larger ones are streamed)
IDLE_S = 60  # (for a request's head; a response may take longer: long polls)
RESPONSE_S = 300
COOKIES = (b"__Host-coulomb_session", b"coulomb_session")
AGG_HELD = "~aggregate"  # (serve.AGG_HELD: who holds the aggregation roles, as an account's holder)
AGG_PATHS = (b"/heads", b"/query", b"/cache", b"/c/")
_HOP = {b"connection", b"keep-alive", b"proxy-connection", b"te", b"upgrade"}


def _account(cookie: bytes) -> str | None:
    for part in cookie.split(b";"):
        k, _, v = part.strip().partition(b"=")
        if k in COOKIES and b"." in v:
            name = v.rpartition(b".")[0]
            if name and all(c in b"abcdefghijklmnopqrstuvwxyz0123456789-" for c in name):
                return name.decode()
    return None


class Router:
    def __init__(self, kv: KV, trust_proxy: bool = False):
        """`trust_proxy`: a proxy in front writes X-Forwarded-For (kept);
        otherwise it's set to the connection's address."""
        self.kv, self.trust_proxy = kv, trust_proxy
        self._choose = random.SystemRandom().choice

    def pick(self, name: str | None, sites: bool = False, not_: str | None = None) -> tuple[str, str] | None:
        """(worker, its address) for a request: the account's holder, or a worker at random."""
        workers = live_workers(self.kv)
        key = "sites" if sites else "address"
        if name and not sites:
            owner = owner_of(self.kv, name)
            if owner in workers and owner != not_:
                return owner, workers[owner][key]
        ids = sorted(w for w, rec in workers.items() if rec.get(key) and w != not_)
        if not ids:
            return None
        w = self._choose(ids)  # (at random: taking turns would line up with a page's own pattern of requests)
        return w, workers[w][key]

    def address_of(self, worker: str, sites: bool = False) -> str | None:
        rec = live_workers(self.kv).get(worker)
        return rec.get("sites" if sites else "address") if rec else None

    # --- a connection ------------------------------------------------------------------------------

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, sites: bool = False):
        try:
            await self._handle(reader, writer, sites)
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, OSError):
            pass
        finally:
            writer.close()

    async def _handle(self, reader, writer, sites):
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), IDLE_S)
        lines = head[:-4].split(b"\r\n")
        request, fields = lines[0], []
        for line in lines[1:]:
            k, sep, v = line.partition(b":")
            if sep:
                fields.append((k.strip(), v.strip()))
        names = {k.lower(): v for k, v in fields}
        peer = writer.get_extra_info("peername")
        peer = peer[0] if isinstance(peer, tuple) and peer else ""
        out = [request]
        for k, v in fields:
            lk = k.lower()
            if lk in _HOP or lk == b"x-forwarded-for" and not self.trust_proxy:
                continue
            out.append(k + b": " + v)
        if not self.trust_proxy or b"x-forwarded-for" not in names:
            out.append(b"X-Forwarded-For: " + peer.encode())
        out.append(b"Connection: close")
        head = b"\r\n".join(out) + b"\r\n\r\n"
        raw_n = names.get(b"content-length", b"0").strip() or b"0"
        n = int(raw_n) if raw_n.isdigit() else 0  # (not a length: the worker says so; nothing more is read)
        body = await asyncio.wait_for(reader.readexactly(n), IDLE_S) if n <= BUFFER_MAX else None

        path = request.split(b" ")[1] if request.count(b" ") >= 2 else b""
        held = AGG_HELD if not sites and path.startswith(AGG_PATHS) else None  # (the aggregation roles' worker)
        target = self.pick(held or _account(names.get(b"cookie", b"")), sites)
        for attempt in (0, 1):
            if target is None:
                writer.write(_plain(503, b"no worker is running"))
                return
            worker, address = target
            try:
                up_r, up_w = await _connect(address)
            except OSError:  # (gone since its heartbeat: another, if the request can be sent again)
                target = self.pick(None, sites, not_=worker) if body is not None and attempt == 0 else None
                continue
            try:
                up_w.write(head + (body or b""))
                if body is None:
                    await _copy(reader, up_w, n)
                await up_w.drain()
                rhead = await asyncio.wait_for(up_r.readuntil(b"\r\n\r\n"), RESPONSE_S)
                status = rhead.split(b" ", 2)[1] if rhead.count(b" ") >= 2 else b""
                if status == b"421":
                    owner = _field(rhead, OWNER_HEADER.encode())
                    there = self.address_of(owner.decode(), sites) if owner else None
                    if attempt == 0 and body is not None and there:
                        target = (owner.decode(), there)
                        continue
                    writer.write(_plain(503, b"a moment, please", retry=True))
                    return
                writer.write(rhead)
                while chunk := await asyncio.wait_for(up_r.read(65536), RESPONSE_S):
                    writer.write(chunk)
                    await writer.drain()
                return
            finally:
                up_w.close()
        writer.write(_plain(502, b"no worker answered"))


async def _connect(address: str):
    if address.startswith("unix:"):
        return await asyncio.open_unix_connection(address[len("unix:"):], limit=HEAD_MAX)
    host, _, port = address.rpartition(":")
    return await asyncio.open_connection(host, int(port), limit=HEAD_MAX)


async def _copy(reader, writer, n: int):
    while n > 0:
        chunk = await asyncio.wait_for(reader.read(min(n, 65536)), IDLE_S)
        if not chunk:
            raise ConnectionError("the client stopped sending")
        writer.write(chunk)
        await writer.drain()
        n -= len(chunk)


def _field(head: bytes, name: bytes) -> bytes | None:
    for line in head.split(b"\r\n")[1:]:
        k, sep, v = line.partition(b":")
        if sep and k.strip().lower() == name.lower():
            return v.strip()
    return None


def _plain(status: int, text: bytes, retry: bool = False) -> bytes:
    reason = {502: b"Bad Gateway", 503: b"Service Unavailable"}[status]
    return (b"HTTP/1.0 %d %s\r\nContent-Type: text/plain\r\nContent-Length: %d\r\n%sConnection: close\r\n\r\n%s"
            % (status, reason, len(text), b"Retry-After: 1\r\n" if retry else b"", text))


async def run(router: Router, listen: tuple[str, int], sites: tuple[str, int] | None = None, tls=None):
    """Serve until cancelled. `tls`: (cert, key) to end TLS here."""
    ssl_ctx = None
    if tls:
        import ssl

        ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ssl_ctx.load_cert_chain(*tls)
    servers = [await asyncio.start_server(router.handle, *listen, ssl=ssl_ctx, limit=HEAD_MAX)]
    if sites:
        servers.append(await asyncio.start_server(lambda r, w: router.handle(r, w, sites=True), *sites,
                                                  limit=HEAD_MAX))
    await asyncio.gather(*(s.serve_forever() for s in servers))
