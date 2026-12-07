"""The server's defences (an audit, 2026-12): sites are sandboxed, or served
from an address of their own; form redirects stay on our pages; forms
posted from other sites are refused; web accounts can't make the server
fetch from this machine or its network; responses have a size limit."""

import http.server
import threading

import pytest

from coulomb import transport
from coulomb.serve import (
    load_config,
    parse_args,
    respond,
    respond_sites,
    server_info,
    wsgi_app,
)
from coulomb.transport import FetchError, HttpFetcher, http_request
from coulomb_app.hosted import _back, _same_origin, reachable

from .test_hosted import BASE, Browser, Server

SITES = "https://sites.example/"


@pytest.fixture
def server(tmp_path):
    s = Server(tmp_path)
    yield s
    s.web.stop()


def test_sites_are_sandboxed(server):
    b = Browser(server)
    b.post("/app/signup", name="alice", password="correct horse")
    for path in ("/s/alice/", "/s/alice/nothing-here.html", "/s/NOT A NAME/"):
        _, h, _ = respond(server.roles, "GET", path)
        assert h["Content-Security-Policy"].startswith("sandbox;") and "script-src" not in h["Content-Security-Policy"]
        assert h["X-Content-Type-Options"] == "nosniff"
    assert respond(server.roles, "GET", "/no/such/thing")[1]["X-Content-Type-Options"] == "nosniff"


def test_sites_from_their_own_address(tmp_path):
    s = Server(tmp_path, sites_url=SITES)
    try:
        alice, bob = Browser(s), Browser(s)
        alice.post("/app/signup", name="alice", password="correct horse")
        assert SITES + "alice/" in alice.get("/app/")[1]
        alice.post("/app/post", text="over there")
        status, h, _ = respond(s.roles, "GET", "/s/alice/index.html?x=1")
        assert status == 301 and h["Location"] == SITES + "alice/index.html?x=1"  # (old links still work)
        status, h, out = respond_sites(s.roles, "GET", "/alice/")
        assert status == 200 and b"over there" in out and h["Content-Security-Policy"].startswith("sandbox")
        assert respond_sites(s.roles, "POST", "/alice/")[0] == 405
        status, h, _ = respond_sites(s.roles, "GET", "/alice/", {"sec-fetch-dest": "document"}, s.web)
        assert status == 303 and h["Location"] == BASE + "app/people/" + s.web.accounts["alice"].identity
        assert respond_sites(s.roles, "GET", "/app/")[0] == 404  # (only sites there)
        assert server_info(s.roles, BASE)["sites"] == SITES + "{name}/"

        bob.post("/app/signup", name="bob", password="battery staple")
        _, page = bob.get("/app/people")
        assert "location value='" + SITES + "alice/'" in page and "Followed elsewhere" not in page
        import re

        ident = re.search(r"name=identity value='([^']+)'", page).group(1)
        bob.post("/app/follow", identity=ident, location=SITES + "alice/", back="/app/people")
        s.web.sync_all(wait=True)  # (read in-process, not over the network)
        assert "over there" in bob.get("/app/")[1]

        status = []
        out = b"".join(wsgi_app(s.roles, sites=True)({"REQUEST_METHOD": "GET", "PATH_INFO": "/alice/"},
                                                     lambda st, hd: status.append(st)))
        assert status == ["200 OK"] and b"over there" in out
    finally:
        s.web.stop()


def test_sites_config(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('[sites]\nurl = "https://sites.example/"\nlisten = "127.0.0.1:8081"\n')
    assert load_config(str(f)) == {"sites_url": SITES, "sites_listen": "127.0.0.1:8081"}
    a = parse_args(["--config", str(f)])
    assert (a.sites_url, a.sites_listen) == (SITES, "127.0.0.1:8081")
    with pytest.raises(SystemExit):
        parse_args(["--sites-url", SITES])  # (and where to listen for it?)
    f.write_text('[sites]\nlisten = "8081"\n')
    with pytest.raises(Exception, match="host:port"):
        load_config(str(f))


@pytest.mark.parametrize(("back", "to"), [
    ("/app/people", "/app/people"),
    ("/app/post/abc%3D?x=1#p-abc", "/app/post/abc%3D?x=1#p-abc"),
    ("/app/\r\nSet-Cookie: x=1", "/app/"),
    ("/app/%0d%0aSet-Cookie:%20x=1", "/app/%0d%0aSet-Cookie:%20x=1"),  # (still encoded: harmless)
    ("/app/../s/evil/", "/app/"),
    ("/app/%2e%2e/s/evil/", "/app/"),
    ("/app//evil.example/", "/app/"),
    ("https://evil.example/app/", "/app/"),
    ("/app/\\evil", "/app/"),
    ("/app/<script>", "/app/"),
])
def test_form_redirects_stay_on_our_pages(back, to):
    assert _back({"back": back}) == to


def test_forms_from_elsewhere_are_refused(server):
    b = Browser(server)
    b.post("/app/signup", name="alice", password="correct horse")
    for headers in ({"origin": "https://evil.example"}, {"origin": "null"},
                    {"sec-fetch-site": "cross-site"}):
        status, _ = b.go("POST", "/app/post", {"text": "forged"}, headers=headers)
        assert status == 403
    status, _ = b.go("POST", "/app/login", {"name": "alice", "password": "correct horse"},
                     headers={"origin": "https://evil.example"})
    assert status == 403  # (signing someone in to an account of yours, too)
    assert "forged" not in b.get("/app/")[1]
    b.go("POST", "/app/post", {"text": "ours"}, headers={"origin": BASE.rstrip("/"), "host": "127.0.0.1:9"})
    assert "ours" in b.get("/app/")[1]
    assert _same_origin({"origin": "http://127.0.0.1:8080", "host": "127.0.0.1:8080"}, BASE)
    assert _same_origin({"sec-fetch-site": "same-origin"}, BASE) and _same_origin({}, BASE)


def test_cookie_over_https(tmp_path):
    s = Server(tmp_path, public="https://box.example/")
    try:
        cookie = s.web._cookie("t", 60)
        assert cookie.startswith("__Host-coulomb_session=t; Path=/;") and "Secure" in cookie
        b = Browser(s)
        _, page = b.post("/app/signup", name="alice", password="correct horse")
        assert b.cookie.startswith("__Host-") and "Sign out" in page
    finally:
        s.web.stop()


@pytest.mark.parametrize(("server_at", "url", "ok"), [
    ("https://box.example/", "https://other.example/", True),
    ("https://box.example/", "http://other.example/", False),  # (plain http: only nearby)
    ("https://box.example/", "file:///etc/", False),
    ("https://box.example/", "https://127.0.0.1:11434/", False),
    ("https://box.example/", "https://localhost/", False),
    ("https://box.example/", "http://192.168.1.5/", False),
    ("https://box.example/", "http://169.254.169.254/", False),  # (cloud metadata)
    ("https://box.example/", "https://[::ffff:127.0.0.1]/", False),
    ("https://box.tail1.ts.net/", "http://100.101.102.103/", True),  # (a friend on the tailnet)
    ("https://box.tail1.ts.net/", "https://friend.tail1.ts.net/", True),
    ("https://box.tail1.ts.net/", "http://127.0.0.1:11434/", False),  # (but not this machine)
    ("https://box.tail1.ts.net/", "http://169.254.169.254/", False),
    ("http://localhost:8080/", "http://127.0.0.1:8081/", True),  # (a dev server: anything nearby)
])
def test_what_web_accounts_may_reach(server_at, url, ok):
    assert reachable(server_at)(url) is ok


def test_following_from_here_is_checked(tmp_path):
    s = Server(tmp_path, public="https://box.example/")
    try:
        b = Browser(s)
        b.post("/app/signup", name="alice", password="correct horse")
        for loc in ("file:///etc/", "http://127.0.0.1:11434/"):
            _, page = b.post("/app/follow", identity="x", location=loc, back="/app/people")
            assert "can&#x27;t be followed from here" in page or "can't be followed from here" in page
        f = HttpFetcher(allow=reachable("https://box.example/"))
        with pytest.raises(FetchError, match="not allowed"):
            f.get("http://127.0.0.1:1/coulomb/identity.cbor")
    finally:
        s.web.stop()


@pytest.fixture
def local_http():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/away":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", "5000")
            self.end_headers()
            self.wfile.write(b"x" * 5000)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_responses_are_limited(local_http, monkeypatch):
    assert http_request("GET", local_http + "/big")[1] == b"x" * 5000
    monkeypatch.setattr(transport, "RESPONSE_MAX", 4096)
    with pytest.raises(FetchError, match="too large"):
        http_request("GET", local_http + "/big")


def test_redirects_are_checked(local_http):
    def allow(url):
        return "169.254." not in url

    with pytest.raises(FetchError, match="isn't allowed"):
        HttpFetcher(allow=allow).get(local_http + "/away")


def test_errors_say_little(server, monkeypatch):
    b = Browser(server)
    b.post("/app/signup", name="alice", password="correct horse")

    def boom(*a, **k):
        raise RuntimeError("/srv/secret/path exploded")

    monkeypatch.setattr(server.web, "_get", boom)
    status, h, out = respond(server.roles, "GET", "/app/", b"", {"cookie": b.cookie}, server.web)
    assert status == 500 and b"secret" not in out and h["X-Content-Type-Options"] == "nosniff"


def test_invite_links(tmp_path):
    from coulomb.host import parse_invite, resolve_invite
    from coulomb.serve import invite_for
    from coulomb_app.controller import Client

    s = Server(tmp_path, sites_url=SITES)
    try:
        link = invite_for(s.roles, BASE, "carol")
        assert link.startswith(BASE + "app/join/") and "?name=carol#" in link
        inv = parse_invite(link)
        got = resolve_invite(inv, s.web.fetcher)  # (the server's /.well-known/coulomb.json)
        assert got["sites"] == SITES and got["url"] == BASE + "host/" and got["name"] == "carol"
        assert set(got["roles"]) == {"inbox", "prekeys", "sequencer", "push"}
        with pytest.raises(ValueError, match="key doesn't match"):
            resolve_invite({**inv, "key": "aaaaaaaaaaaaaaaa"}, s.web.fetcher)
        for bad in ("coulomb-invite:abc", "https://box.example/somewhere", "ftp://x/app/join/abc"):
            with pytest.raises(ValueError, match="isn't an invite link"):
                parse_invite(bad)

        app = Client(tmp_path / "app", s.web.fetcher, master=None)  # (an app, reaching the server in-process)
        app.service_net = s.web.net
        out = app.create_from_invite("Carol", link, passphrase="app pass")
        assert out["location"] == SITES + "carol/"
        p = app.profile(out["id"])
        p.post("from the app")
        p.flush()
        assert b"from the app" in respond_sites(s.roles, "GET", "/carol/")[2]
        p.close()

        status, _, page = respond(s.roles, "GET", "/app/join/xyz")  # (no web front end: the app opens it)
        assert status == 200 and b"Coulomb app" in page
    finally:
        s.web.stop()


def test_guessing_across_names_is_capped_too(server, monkeypatch):
    from coulomb_app import hosted

    monkeypatch.setattr(hosted, "ALL_TOO_MANY", 3)
    b = Browser(server)
    b.post("/app/signup", name="alice", password="correct horse")
    b.post("/app/logout")
    for _ in range(3):  # (each a different account in practice: one name stays under its own cap)
        server.web.failures.clear()
        _, page = b.post("/app/login", name="alice", password="wrong")
        assert "wrong password" in page
    _, page = b.post("/app/login", name="alice", password="correct horse")
    assert "Too many tries" in page  # (refused before the passphrase is even tried)
    server.web.all_failures.clear()
    _, page = b.post("/app/login", name="alice", password="correct horse")
    assert "Too many tries" not in page
