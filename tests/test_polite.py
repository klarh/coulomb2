"""Reading other hosts politely (transport.Polite): their caching kept to, conditional
requests, polls of unchanged files asked less often, and hosts that ask us to wait left
alone; and our own server answering such requests cheaply (serve.validated)."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from coulomb import transport
from coulomb.serve import validated
from coulomb.transport import POLL_MAX_S, HttpError, HttpFetcher, polling


class Host:
    """A file at /head.cbor with the headers we choose; every request kept."""

    def __init__(self):
        self.body, self.headers, self.status = b"v1", {"Cache-Control": "no-cache", "ETag": '"1"'}, 200
        self.asked: list[dict] = []
        host = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                host.asked.append({k.lower(): v for k, v in self.headers.items()})
                etag = host.headers.get("ETag")
                if host.status == 200 and etag and self.headers.get("If-None-Match") == etag:
                    self.send_response(304)
                    self.send_header("ETag", etag)
                    self.end_headers()
                    return
                self.send_response(host.status)
                for k, v in host.headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(host.body)))
                self.end_headers()
                self.wfile.write(host.body)

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/head.cbor"


@pytest.fixture
def host():
    h = Host()
    yield h
    h.srv.shutdown()


@pytest.fixture
def clock(monkeypatch):
    t = [1_000_000.0]
    monkeypatch.setattr(transport.time, "time", lambda: t[0])
    return t


def test_a_hosts_caching_is_kept_to(host, clock):
    host.headers = {"Cache-Control": "max-age=600"}  # (as GitHub Pages says)
    f = HttpFetcher()
    assert f.get(host.url, mutable=True) == b"v1"
    host.body = b"v2"
    clock[0] += 599
    assert f.get(host.url, mutable=True) == b"v1" and len(host.asked) == 1  # (it said it's good this long)
    assert HttpFetcher().get(host.url, mutable=True) == b"v1"  # (and another account's fetcher shares it)
    clock[0] += 2
    assert f.get(host.url, mutable=True) == b"v2" and len(host.asked) == 2


def test_unchanged_files_are_asked_after_conditionally(host, clock):
    f = HttpFetcher()
    assert f.get(host.url, mutable=True) == b"v1"
    assert "if-none-match" not in host.asked[0]
    assert f.get(host.url, mutable=True) == b"v1"  # (no-cache: asked each time someone reads it...)
    assert host.asked[1]["if-none-match"] == '"1"'  # (... but answered with no body when it's the same)
    host.body, host.headers = b"v2", {"Cache-Control": "no-cache", "ETag": '"2"'}
    assert f.get(host.url, mutable=True) == b"v2"


def test_polls_of_what_doesnt_change_slow_down(host, clock):
    f = HttpFetcher()
    with polling():
        f.get(host.url, mutable=True)
        clock[0] += 3
        f.get(host.url, mutable=True)
        assert len(host.asked) == 1  # (fetched a moment ago, for anyone here)
        gaps = []
        for _ in range(12):  # (polling every second: how long between the requests that go out)
            n, start = len(host.asked), clock[0]
            while len(host.asked) == n:
                clock[0] += 1
                f.get(host.url, mutable=True)
            gaps.append(clock[0] - start)
        assert gaps[0] <= 20 and gaps[1] < gaps[2] < gaps[3] < gaps[4]
        assert max(gaps) == POLL_MAX_S
        assert f.get(host.url, mutable=True) == b"v1"
    host.body, host.headers = b"v2", {"Cache-Control": "no-cache", "ETag": '"2"'}
    assert f.get(host.url, mutable=True) == b"v2"  # (someone asking, not a poll: fresh)
    with polling():
        n = len(host.asked)
        clock[0] += 6
        f.get(host.url, mutable=True)
        assert len(host.asked) == n + 1  # (changed: asked often again)


def test_a_host_asking_us_to_wait_is_left_alone(host, clock):
    f = HttpFetcher()
    assert f.get(host.url, mutable=True) == b"v1"
    host.status, host.headers = 429, {"Retry-After": "120"}
    with pytest.raises(HttpError):
        f.get(host.url, mutable=True)
    n = len(host.asked)
    clock[0] += 60
    assert f.get(host.url, mutable=True) == b"v1"  # (what we had, meanwhile)
    with pytest.raises(HttpError):
        f.get(host.url.replace("head", "o/x"))  # (nothing to give: not asked either)
    assert len(host.asked) == n
    clock[0] += 61
    host.status, host.headers = 200, {"Cache-Control": "no-cache"}
    assert f.get(host.url, mutable=True) == b"v1" and len(host.asked) == n + 1


def test_our_heads_answer_a_reader_holding_them_with_304():
    head = {"Content-Type": "application/cbor", "Cache-Control": "no-cache"}
    status, h, out = validated("GET", 200, head, b"head", {})
    assert status == 200 and out == b"head"
    status, h2, out = validated("GET", 200, head, b"head", {"if-none-match": h["ETag"]})
    assert status == 304 and out == b"" and h2["ETag"] == h["ETag"]
    assert validated("GET", 200, head, b"new", {"if-none-match": h["ETag"]})[0] == 200
    # (files that don't change, and private answers, are left as they were)
    assert "ETag" not in validated("GET", 200, {"Cache-Control": "public, max-age=31536000, immutable"}, b"x", {})[1]
    assert "ETag" not in validated("GET", 200, {"Cache-Control": "no-store"}, b"x", {})[1]
