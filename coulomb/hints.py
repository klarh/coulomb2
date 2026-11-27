"""Push hints (Stage 1, design §10).

A hint says "identity X's view V may have advanced to seq N; look at these
locations". It carries no authority: receivers only use it to decide *when* to
run an ordinary verified sync, so a forged hint costs one wasted fetch.

A *writer hint* ("writer": W) says "writer W of identity X may have new
commits up to seq N": a device tells its identity's builder, which then pulls
only that writer (`Repo.handle_hint`) instead of polling every writer.
"""

from __future__ import annotations

import queue
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .codec import decode, encode
from .transport import Fetcher

HINT_MAX = 4096


def make_hint(iid: bytes, view: str, seq: int, locations: list[str], writer: bytes | None = None) -> bytes:
    h = {"t": "coulomb.hint", "id": iid, "view": view, "seq": seq, "locations": list(locations)}
    if writer is not None:
        h["writer"] = writer
    return encode(h)


def parse_hint(data: bytes) -> dict:
    h = decode(data, HINT_MAX)
    if not (isinstance(h, dict) and h.get("t") == "coulomb.hint" and isinstance(h.get("id"), bytes)
            and isinstance(h.get("seq"), int) and isinstance(h.get("view"), str)
            and isinstance(h.get("locations"), list) and all(isinstance(u, str) for u in h["locations"])
            and isinstance(h.get("writer", b""), bytes)):
        raise ValueError("malformed hint")
    return h


def send_hint(endpoint: str, hint: bytes, timeout: float = 10) -> bool:
    req = urllib.request.Request(endpoint, data=hint, method="POST", headers={"Content-Type": "application/cbor"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200 <= r.status < 300
    except OSError:
        return False  # hints are best-effort


def handle_hint(store, hint: dict, fetcher: Fetcher):
    """Sync the hinted source if we follow it and the hint is ahead of what we
    have verified. Returns the SyncReport, or None if the hint was ignored."""
    from .sync import subscriptions, sync_source

    if "writer" in hint or hint["id"] not in subscriptions(store) or hint["view"] != "mine":
        return None
    last, _ = store.latest_checkpoint(hint["id"], "mine")
    if last is not None and last["seq"] >= hint["seq"]:
        return None
    return sync_source(store, hint["id"], fetcher)


class HintServer:
    """Tiny HTTP endpoint accepting POSTed hints. Runs in a background thread and
    puts each well-formed hint on `queue`; the application handles them on its
    own thread (the store is single-threaded), e.g.

        while True: handle_hint(store, server.queue.get(), fetcher)
    """

    def __init__(self, host: str = "127.0.0.1", port: int = 0):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n > HINT_MAX:
                    self.send_response(413)
                    self.end_headers()
                    return
                try:
                    hint = parse_hint(self.rfile.read(n))
                except ValueError:
                    self.send_response(400)
                    self.end_headers()
                    return
                outer.queue.put(hint)
                self.send_response(202)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.queue: queue.Queue[dict] = queue.Queue()
        self.httpd = ThreadingHTTPServer((host, port), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}/"

    def start(self):
        self.thread.start()
        return self

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
