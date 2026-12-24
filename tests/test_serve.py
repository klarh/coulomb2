"""Deploying the live services (design C.L.2): the key-value store behind
them, one server serving many identities that enroll themselves, several
processes sharing one store, restarts, and the WSGI app."""

import io

import pytest

from coulomb.codec import decode, encode
from coulomb.crypto import SigningKey
from coulomb.kv import MemoryKV, open_kv
from coulomb.serve import make_roles, wsgi_app
from coulomb.services import LocalNet, Sequencer, ServiceError, call, signed_by

from .test_dm import friends, note

SVC = "https://svc.example/"


@pytest.fixture(params=["memory", "sqlite"])
def kv(request, tmp_path):
    t = [1000]
    store = MemoryKV(lambda: t[0]) if request.param == "memory" else open_kv(f"sqlite:///{tmp_path}/kv.db",
                                                                             lambda: t[0])
    store.t = t
    return store


def test_kv_operations(kv):
    kv.put("a", "x/1", b"one")
    kv.putc("a", "x/2", {"n": 2})
    kv.put("a", "y", b"other")
    kv.put("b", "x/1", b"elsewhere")
    assert kv.get("a", "x/1") == b"one" and kv.getc("a", "x/2") == {"n": 2} and kv.get("a", "nope") is None
    assert [k for k, _ in kv.scan("a", "x/")] == ["x/1", "x/2"] and kv.count("a", "x/") == 2
    assert [k for k, _ in kv.scan("a", "x/", after="x/1")] == ["x/2"]
    assert [k for k, _ in kv.scan("a", limit=1)] == ["x/1"]
    assert not kv.add("a", "x/1", b"again") and kv.get("a", "x/1") == b"one"
    assert kv.delete("a", "x/1") and not kv.delete("a", "x/1")
    kv.put("a", "brief", b"soon gone", ttl_ms=50)
    assert kv.get("a", "brief") == b"soon gone"
    kv.t[0] += 51
    assert kv.get("a", "brief") is None and kv.count("a", "brief") == 0 and not kv.delete("a", "brief")
    assert kv.add("a", "brief", b"back")  # an expired key is absent


def test_two_processes_share_one_store(tmp_path):
    """Two server processes on one SQLite file: a sequencer's next entry is
    claimed atomically, so racing posts can't both win."""
    t = [10_000]
    kv1, kv2 = (open_kv(f"sqlite:///{tmp_path}/s.db", lambda: t[0]) for _ in range(2))
    key = SigningKey.generate()
    s1, s2 = Sequencer(key, kv1, lambda: t[0]), Sequencer(key, kv2, lambda: t[0])
    net = LocalNet({"https://one/": s1, "https://two/": s2})
    post = SigningKey.generate()
    gid = bytes(16)
    one, two = {"url": "https://one/", "key": key.public}, {"url": "https://two/", "key": key.public}
    call(net, one, "create", {"group": gid, "key": post.public}, (post, t[0]))
    assert call(net, two, "post", {"group": gid, "after": 0, "data": b"a"}, (post, t[0]))["seq"] == 1
    with pytest.raises(ServiceError, match="conflict"):
        call(net, one, "post", {"group": gid, "after": 0, "data": b"b"}, (post, t[0]))
    assert [e["data"] for e in call(net, one, "fetch", {"group": gid, "after": 0}, (post, t[0]))] == [b"a"]
    # a request replayed to the other process is refused too (nonces are in the store)
    body = encode(signed_by(post, "fetch", {"group": gid, "after": 0}, t[0]))
    assert b"error" not in s1.handle(body)[:12] and b"replayed" in s2.handle(body)


def test_one_server_many_identities_enrolling_themselves(world, tmp_path):
    r = friends(world, "alice", "bob", "carol")
    a, b, c = r["alice"], r["bob"], r["carol"]
    key = SigningKey.generate()
    roles = make_roles(key, open_kv(f"sqlite:///{tmp_path}/srv.db", world.clock), world.fetcher,
                       ("inbox", "prekeys"), open=True, clock=world.clock)
    net = LocalNet({SVC + path.strip("/") + "/": svc for path, svc in roles.items()})
    for name, x in (("alice", a), ("bob", b)):  # carol lists no services
        x.dm.net = net
        x.set_services([{"kind": "inbox", "url": SVC + "inbox/", "key": key.public},
                        {"kind": "prekeys", "url": SVC + "prekeys/", "key": key.public}])
        world.build_publish(x, name)
    c.dm.net = net
    for x in (a, b, c):
        x.sync(world.fetcher)
    # each enrolls on first use (stocking prekeys), with no operator step
    assert a.dm.replenish_prekeys() == 20 and b.dm.replenish_prekeys() == 20
    inbox = roles["/inbox"]
    assert {k for k, _ in inbox.kv.scan("tenants")} == {a.iid.hex(), b.iid.hex()}
    a.dm.send(b.iid, note("to bob, by his inbox"))
    c.dm.send(a.iid, note("to alice, by hers"))
    assert inbox.items(b.iid) and inbox.items(a.iid)
    assert [x["inner"]["text"] for x in b.dm.receive([a.iid])] == ["to bob, by his inbox"]
    assert [x["inner"]["text"] for x in a.dm.receive([b.iid, c.iid])] == ["to alice, by hers"]
    assert inbox.items(a.iid) == {} == inbox.items(b.iid)

    # an identity that doesn't list the server can't enroll; a closed server takes none
    dev = (SigningKey(c.keys["publisher"]), c.iid, c.keys["wid"], world.clock())
    with pytest.raises(ServiceError, match="doesn't list this service"):
        call(net, {"url": SVC + "inbox/", "key": key.public}, "enroll", {"locations": [world.url("carol")]}, dev)
    closed = make_roles(key, MemoryKV(world.clock), world.fetcher, ("inbox",), clock=world.clock)["/inbox"]
    with pytest.raises(ServiceError, match="doesn't take new identities"):
        call(LocalNet({"u": closed}), {"url": "u", "key": key.public}, "enroll",
             {"locations": [world.url("alice")]}, (SigningKey(a.keys["publisher"]), a.iid, a.keys["wid"], world.clock()))

    # a restart (a new process on the same store) keeps tenants and waiting items
    a.dm.send(b.iid, note("across a restart"))
    again = make_roles(key, open_kv(f"sqlite:///{tmp_path}/srv.db", world.clock), world.fetcher,
                       ("inbox", "prekeys"), open=True, clock=world.clock)
    net.services.update({SVC + path.strip("/") + "/": svc for path, svc in again.items()})
    assert [x["inner"]["text"] for x in b.dm.receive([a.iid])] == ["across a restart"]


def test_wsgi_app_routes_roles(world):
    key = SigningKey.generate()
    roles = make_roles(key, MemoryKV(world.clock), world.fetcher, ("sequencer", "witness"), clock=world.clock)
    app = wsgi_app(roles)
    post = SigningKey.generate()
    body = encode(signed_by(post, "create", {"group": bytes(16), "key": post.public}, world.clock()))
    status = []

    def start(s, headers):
        status.append(s)

    out = b"".join(app({"REQUEST_METHOD": "POST", "PATH_INFO": "/sequencer", "CONTENT_LENGTH": str(len(body)),
                        "wsgi.input": io.BytesIO(body)}, start))
    assert status[-1] == "200 OK" and decode(out)["result"] == {"seq": 0, "chain": bytes(32)}
    app({"REQUEST_METHOD": "POST", "PATH_INFO": "/inbox", "CONTENT_LENGTH": "0", "wsgi.input": io.BytesIO()}, start)
    assert status[-1] == "404 Not Found"  # not a role of this server
    app({"REQUEST_METHOD": "GET", "PATH_INFO": "/sequencer"}, start)
    assert status[-1] == "405 Method Not Allowed"


# --- a config file, and what a server says it offers ---------------------------------------------

CONFIG = """\
public_url = "https://box.example.ts.net/"
listen = "0.0.0.0:8090"
store = "sqlite:///data/state.db"
key = "data/service.key"
open = true

[roles]
host = true
inbox = true
prekeys = true
sequencer = true
push = false

[host]
open_signup = true
quota_mb = 50

[web]
enabled = true
dir = "accounts"
remember_days = 7
apps = ["chat"]
"""


def test_config_file(tmp_path):
    from coulomb.serve import load_config, parse_args

    f = tmp_path / "server.toml"
    f.write_text(CONFIG)
    c = load_config(str(f))
    assert c == {"public_url": "https://box.example.ts.net/", "host": "0.0.0.0", "port": 8090,
                 "store": f"sqlite:///{tmp_path}/data/state.db", "key": f"{tmp_path}/data/service.key",
                 "open": True, "roles": "inbox,prekeys,sequencer,host", "open_signup": True, "quota_mb": 50,
                 "web": True, "web_dir": f"{tmp_path}/accounts", "web_remember_days": 7,
                 "web_apps": ["chat"]}
    a = parse_args(["--config", str(f), "--port", "9000", "--roles", "push"])  # (flags win)
    assert (a.port, a.roles, a.host, a.quota_mb, a.web) == (9000, "push", "0.0.0.0", 50, True)
    assert a.public_url == "https://box.example.ts.net/"
    assert load_config(_toml(tmp_path, 'listen = "[::1]:8080"\nstore = "memory:"'))["host"] == "::1"


def _toml(tmp_path, text):
    f = tmp_path / "c.toml"
    f.write_text(text)
    return str(f)


@pytest.mark.parametrize(("text", "says"), [
    ("prot = 8080", "prot: no such setting"),
    ("[roles]\nhosting = true", "no such role"),
    ("[roles]\nhost = false", "turns every role off"),
    ("[roles]\nhost = 1", "must be true or false"),
    ('[host]\nquota_mb = "lots"', "must be a whole number"),
    ("[host]\nopen_signup = 1", "must be true or false"),
    ("[web]\nremember_days = true", "must be a whole number"),
    ('listen = "8080"', "host:port"),
    ("tenants = [1]", "a list of texts"),
    ("[mailbox]\nx = 1", "no such setting or table"),
    ("open = ", "Invalid"),
])
def test_config_mistakes_are_errors(tmp_path, text, says):
    from coulomb.serve import ConfigError, load_config, parse_args

    with pytest.raises(ConfigError, match=says):
        load_config(_toml(tmp_path, text))
    with pytest.raises(SystemExit):  # (the command line says so and stops)
        parse_args(["--config", str(tmp_path / "c.toml")])


def test_config_has_every_server_setting(tmp_path, capsys):
    """What a deployment sets lives in the file (no flags beside --config), and
    --check-config says whether it's usable (exit 0) or why not."""
    from coulomb.crypto import SigningKey
    from coulomb.ids import identity_text
    from coulomb.serve import main, parse_args

    owner = identity_text(SigningKey.generate().public)
    f = _toml(tmp_path, f'store = "sqlite:///s.db"\ntrust_proxy = true\nworkers = 3\nowners = ["{owner}"]\n'
                        '[web]\nenabled = true\narchive_opener = "uvx --from coulomb==0.9 coulomb-app"')
    a = parse_args(["--config", f])
    assert (a.trust_proxy, a.workers, a.owner, a.archive_opener) == (
        True, 3, [owner], "uvx --from coulomb==0.9 coulomb-app")
    with pytest.raises(SystemExit) as e:
        main(["--config", f, "--check-config"])
    assert e.value.code == 0 and "usable" in capsys.readouterr().out
    for text in ('workers = 2\nstore = "memory:"', 'owners = ["nobody"]', "workers = 99"):
        with pytest.raises(SystemExit) as e:
            main(["--config", _toml(tmp_path, text), "--check-config"])
        assert e.value.code not in (0, None)


def test_every_flag_has_a_setting(tmp_path, monkeypatch):
    """A deployment's only flag is --config: whatever a running server can be told, the file can
    say (but what's for one run: a dev server, an invite, a check; and the workers' own)."""
    import argparse

    from coulomb import serve

    dests = []

    def grab(self, args=None, namespace=None):
        dests.extend(a.dest for a in self._actions if a.dest != "help")
        raise SystemExit(0)
    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", grab)
    with pytest.raises(SystemExit):
        serve.parse_args([])
    settable = {d for t in serve.CONFIG.values() for d, _ in t.values()} | {"roles", "host", "port", "web_text"}
    one_run = {"config", "check_config", "dev", "invite", "worker_id", "listen_unix", "sites_unix"}
    assert set(dests) - settable - one_run == set()
    f = _toml(tmp_path, '[roles]\nhost = true\nquery = true\n[aggregate]\ntrust_local = true\nsearch_days = 7\n'
                        'labelers = ["c1i=https://x.example/"]\ndir = "agg"')
    got = serve.load_config(f)
    assert got["roles"] == "host,query" and got["trust_local"] and got["search_days"] == 7
    assert got["labeler"] == ["c1i=https://x.example/"] and got["agg_dir"] == str(tmp_path / "agg")
    f = _toml(tmp_path, '[text]\nwelcome = """Hi\n\nthere"""\nfooter = ""\n[web]\npages = "pages"')
    got = serve.load_config(f)
    assert got["web_text"] == ["welcome=Hi\n\nthere"] and got["web_pages"] == str(tmp_path / "pages")
    with pytest.raises(serve.ConfigError, match="no such text"):
        serve.load_config(_toml(tmp_path, '[text]\nwelcom = "x"'))


def test_admin_commands_read_the_config(tmp_path, capsys):
    from coulomb.host import parse_invite
    from coulomb.serve import admin, build, parse_args

    f = tmp_path / "server.toml"
    f.write_text(CONFIG)
    build(parse_args(["--config", str(f)]))  # (the server records its address in the store)
    assert admin(["invite", "erin", "--config", str(f)]) == 0
    link = capsys.readouterr().out.strip()
    assert link.startswith("https://box.example.ts.net/app/join/")
    inv = parse_invite(link)
    assert inv["name"] == "erin" and inv["server"] == "https://box.example.ts.net/" and len(inv["key"]) == 16


def test_well_known(world):
    import json

    from coulomb.serve import WELL_KNOWN, respond, server_info

    key = SigningKey.generate()
    roles = make_roles(key, MemoryKV(world.clock), world.fetcher, ("inbox", "host"), clock=world.clock,
                       public_url=SVC, open_signup=True)
    info = server_info(roles, SVC, open=True, web=True)
    status, headers, out = respond(roles, "GET", WELL_KNOWN, info=info)
    assert status == 200 and headers["Content-Type"] == "application/json"
    assert headers["Access-Control-Allow-Origin"] == "*"  # (an app in a browser may read it)
    from coulomb.ids import b32

    assert json.loads(out) == {"coulomb": 1, "url": SVC, "key": b32(key.public),
                               "roles": {"inbox": SVC + "inbox/", "host": SVC + "host/"}, "enroll": "open",
                               "sites": SVC + "s/{name}/", "signup": "open", "web": SVC + "app/"}
    assert respond(roles, "POST", WELL_KNOWN, info=info)[0] == 405
    only = make_roles(key, MemoryKV(world.clock), world.fetcher, ("push",), clock=world.clock)
    small = server_info(only, SVC)
    assert small["roles"] == {"push": SVC + "push/"} and small["enroll"] == "listed" and small["web"] is None
    assert "signup" not in small and "sites" not in small
    status = []
    out = b"".join(wsgi_app(only, info=small)({"REQUEST_METHOD": "GET", "PATH_INFO": WELL_KNOWN},
                                               lambda s, h: status.append(s)))
    assert status == ["200 OK"] and json.loads(out)["roles"] == {"push": SVC + "push/"}


def test_built_servers_read_their_own_sites_in_process(tmp_path):
    """Behind a proxy that gates the public address (Cloudflare Access), the
    aggregator reaching its own sites by that address would fail: it reads
    them in-process, and elsewhere only where web accounts could."""
    from coulomb.serve import WELL_KNOWN, build, parse_args
    from coulomb.transport import FetchError

    roles = build(parse_args(["--dev", str(tmp_path / "d"), "--public-url", "https://box.example/",
                              "--roles", "host,heads,query", "--trust-local"]))
    agg = roles["/query"].agg
    assert agg.fetcher.get("https://box.example" + WELL_KNOWN) is not None  # (no network here)
    with pytest.raises(FetchError, match="not allowed"):
        agg.fetcher.get("http://127.0.0.1:1/coulomb/identity.cbor")


def test_what_a_server_writes_and_where(tmp_path, monkeypatch):
    from coulomb.serve import build, parse_args, web_dir

    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)

    build(parse_args([]))  # in memory: nothing is written
    build(parse_args(["--dev", str(tmp_path / "dev")]))
    assert list(cwd.iterdir()) == []
    assert (tmp_path / "dev" / "service.key").exists()

    db = tmp_path / "data" / "state.db"
    a = parse_args(["--store", f"sqlite:///{db}"])
    build(a)  # the key and accounts go beside the store
    assert (db.parent / "service.key").exists() and web_dir(a) == str(db.parent / "web-accounts")
    assert list(cwd.iterdir()) == []

    (cwd / "service.key").write_bytes(bytes(range(32)))  # a server set up before keeps its key
    (db.parent / "service.key").unlink()
    build(a)
    assert not (db.parent / "service.key").exists()
