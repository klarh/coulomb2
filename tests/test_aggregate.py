"""Aggregation (design C.A): consent, the trusted set, the head relay, the
query service, the cache, lists and labels."""

import pytest

from coulomb import aggregate as ag
from coulomb import layout
from coulomb.codec import decode, encode
from coulomb.crypto import SigningKey
from coulomb.identity import IdentityError
from coulomb.ids import identity_text
from coulomb.index import links_prefix
from coulomb.services import call
from coulomb.sync import ALL, Selection

from .conftest import POST

FOLLOW = "coulomb.follow@1"


class Net:
    """Services called in process: {url: service}."""

    def __init__(self):
        self.services = {}

    def add(self, url, svc):
        self.services[url] = svc
        return {"url": url, "key": svc.key.public}

    def __call__(self, url, body):
        return self.services[url].handle(body)


@pytest.fixture
def net():
    return Net()


@pytest.fixture
def three(world):
    """alice consents to indexing, carol to serving, bob to nothing."""
    alice, bob, carol = world.identity("alice"), world.identity("bob"), world.identity("carol")
    alice.set_aggregate("index")
    carol.set_aggregate("serve")
    hello = alice.create({"type": POST, "text": "hello #coulomb", "links": [["tag", "coulomb"]]})
    bob.create({"type": POST, "text": "bob's"})
    carol.create({"type": POST, "text": "carol's"})
    for name, r in (("alice", alice), ("bob", bob), ("carol", carol)):
        world.build_publish(r, name)
    return world, alice, bob, carol, hello


def _agg(world, *who, **kw):
    trusted = ag.TrustedSet([(r.iid, [world.url(n)]) for n, r in who])
    return ag.Aggregator(trusted, world.fetcher, **kw)


def test_consent_is_part_of_the_authority(world):
    a = world.identity("a")
    assert a.authority.aggregate is None and not a.authority.allows("index")
    a.set_aggregate("index")
    assert a.authority.allows("index") and not a.authority.allows("serve")
    a.set_services([{"kind": "sequencer", "url": "https://seq.example/", "key": SigningKey.generate().public}])
    assert a.authority.aggregate == "index"  # (kept by other changes)
    a.set_aggregate("serve")
    assert a.authority.allows("index") and a.authority.allows("serve")
    a.set_aggregate(None)
    assert not a.authority.allows("index")
    with pytest.raises((IdentityError, ValueError)):
        a.set_aggregate("everything")


def test_only_consenting_members_are_indexed(three, net):
    world, alice, bob, carol, _ = three
    agg = _agg(world, ("alice", alice), ("bob", bob), ("carol", carol))
    heads = ag.Heads(SigningKey.generate(), agg)
    relay = net.add("https://relay.example/heads/", heads)
    assert set(agg.check_all()) == {alice.iid, carol.iid}
    assert agg.indexed == {alice.iid, carol.iid} and agg.serving == {carol.iid}
    got = call(net, relay, "changes", {"cursor": 0})
    assert got["reset"] and {decode(h)["id"] for h in got["heads"]} == {alice.iid, carol.iid}
    assert call(net, relay, "head", {"iid": bob.iid})["head"] is None

    # nothing changed: an empty answer; then alice posts and only her head comes
    cursor = got["cursor"]
    assert agg.check_all() == []
    assert call(net, relay, "changes", {"cursor": cursor})["heads"] == []
    alice.create({"type": POST, "text": "again"})
    world.build_publish(alice, "alice")
    assert agg.check_all() == [alice.iid]
    got = call(net, relay, "changes", {"cursor": cursor})
    assert not got["reset"] and [decode(h)["id"] for h in got["heads"]] == [alice.iid]
    assert got["cursor"] > cursor

    # alice withdraws consent: she's forgotten
    alice.set_aggregate(None)
    alice.create({"type": POST, "text": "private now"})
    world.build_publish(alice, "alice")
    world.clock.t += 2 * 3_600_000  # (past the hourly identity read)
    agg.clock = lambda: world.clock.t
    from coulomb import sync

    sync_now = sync.now_ms
    sync.now_ms = lambda: world.clock.t
    try:
        agg.check_all()
    finally:
        sync.now_ms = sync_now
    assert alice.iid not in agg.indexed
    assert call(net, relay, "head", {"iid": alice.iid})["head"] is None


def test_readers_sync_through_the_relay_and_verify_its_heads(three, net):
    world, alice, _bob, _carol, hello = three
    dave = world.identity("dave")
    dave.follow(alice.iid, [world.url("alice")], [ALL])
    agg = _agg(world, ("alice", alice))
    relay = net.add("https://relay.example/heads/", ag.Heads(SigningKey.generate(), agg))
    agg.check_all()
    world.fetcher.log.clear()
    out = ag.relay_sync(dave.store, net, relay, world.fetcher)
    assert hello in out[alice.iid].added
    assert world.url("alice") + layout.view_head("mine") not in world.fetcher.log  # (the relay's copy)

    # a relay can't forge a head: a tampered one is skipped
    alice.create({"type": POST, "text": "news"})
    world.build_publish(alice, "alice")
    agg.check_all()
    h = agg.heads.kv.getc("heads", "h/" + alice.iid.hex())
    cp = decode(h["cp"])
    cp["seq"] += 5
    agg.heads.kv.putc("heads", "h/" + alice.iid.hex(), {**h, "cp": encode(cp)})
    world.fetcher.log.clear()
    ag.relay_sync(dave.store, net, relay, world.fetcher)
    # (rejected; the direct check, due on a first relay sync, read the real head from alice)
    assert world.url("alice") + layout.view_head("mine") in world.fetcher.log
    assert dave.store.latest_checkpoint(alice.iid)[1] == alice.store.latest_checkpoint(alice.iid)[1]
    # once checked directly, an hour passes before the next direct check
    agg.heads.kv.putc("heads", "h/" + alice.iid.hex(), h)
    alice.create({"type": POST, "text": "more news"})
    world.build_publish(alice, "alice")
    agg.check_all()
    world.fetcher.log.clear()
    out = ag.relay_sync(dave.store, net, relay, world.fetcher)
    assert out[alice.iid].added and world.url("alice") + layout.view_head("mine") not in world.fetcher.log


def test_trusted_sets_from_follows_and_lists(three):
    world, alice, bob, carol, _ = three
    alice.create({"type": FOLLOW, "links": [["follow", carol.iid]], "locations": [world.url("carol")]})
    world.build_publish(alice, "alice")
    hops = ag.Aggregator(ag.TrustedSet(hops={"seeds": [(alice.iid, [world.url("alice")])], "k": 1}), world.fetcher)
    hops.run(hops.refresh_members, True)
    assert set(hops.members) == {alice.iid, carol.iid}
    none = ag.Aggregator(ag.TrustedSet(hops={"seeds": [(alice.iid, [world.url("alice")])], "k": 0}), world.fetcher)
    assert set(none.run(none.refresh_members, True)) == {alice.iid}
    blocked = ag.Aggregator(ag.TrustedSet(hops={"seeds": [(alice.iid, [world.url("alice")])], "k": 1},
                                          blocks={carol.iid}), world.fetcher)
    assert set(blocked.run(blocked.refresh_members, True)) == {alice.iid}

    # a trust list of bob's names carol and alice
    lid = bob.create(ag.list_record("people I trust", "trust"))
    bob.create(ag.list_item(lid, carol.iid, world.url("carol")))
    bob.create(ag.list_item(lid, alice.iid, world.url("alice"), note="a friend"))
    world.build_publish(bob, "bob")
    lists = ag.Aggregator(ag.TrustedSet(lists=[(lid, [world.url("bob")])]), world.fetcher)
    assert set(lists.run(lists.refresh_members, True)) == {alice.iid, carol.iid}
    assert set(ag.list_members(bob.store, lid)) == {alice.iid, carol.iid}
    with pytest.raises(ValueError):
        ag.list_record("x", "everything")


def test_query_answers_with_pointers(three, net):
    world, alice, bob, carol, hello = three
    reply = carol.create({"type": POST, "text": "hi alice #coulomb",
                          "links": [["reply", hello], ["root", hello], ["tag", "coulomb"]]})
    stranger = bob.create({"type": POST, "text": "unconsented reply", "links": [["reply", hello]]})
    world.build_publish(carol, "carol")
    world.build_publish(bob, "bob")
    agg = _agg(world, ("alice", alice), ("bob", bob), ("carol", carol))
    q = net.add("https://agg.example/query/", ag.Query(SigningKey.generate(), agg))
    agg.check_all()
    got = call(net, q, "replies", {"target": hello})
    assert [i["entity"] for i in got["items"]] == [reply]  # (bob didn't consent)
    item = got["items"][0]
    assert item["owner"] == carol.iid and item["locations"] == [world.url("carol")] and item["cp"]
    assert stranger not in [i["entity"] for i in got["items"]]
    tagged = {i["entity"] for i in call(net, q, "tag", {"tag": "Coulomb"})["items"]}
    assert tagged == {hello, reply}
    # pointers only: the index holds no records
    assert agg.run(lambda: agg.index.entity(reply).record) is None

    # paging
    for i in range(4):
        carol.create({"type": POST, "text": f"more {i}", "links": [["reply", hello]]})
    world.build_publish(carol, "carol")
    agg.check_all()
    seen, before = [], None
    while True:
        page = call(net, q, "replies", {"target": hello, "n": 2, **({"before": before} if before else {})})
        seen += [i["entity"] for i in page["items"]]
        before = page["next"]
        if before is None:
            break
    assert len(seen) == 5 and len(set(seen)) == 5


def test_the_cache_serves_only_consented_immutable_files(three, net):
    world, alice, _bob, carol, hello = three
    post = carol.create({"type": POST, "text": "cache me"})
    world.build_publish(carol, "carol")
    agg = _agg(world, ("alice", alice), ("carol", carol))
    heads = ag.Heads(SigningKey.generate(), agg)
    cache = ag.Cache(SigningKey.generate(), agg)
    agg.check_all()
    obj = layout.obj(carol.get(post).entry["v"])
    status, hdrs, data = cache.serve(f"{identity_text(carol.iid)}/{obj}")
    assert status == 200 and decode(data)["text"] == "cache me" and "max-age" in hdrs["Cache-Control"]
    assert cache.serve(f"{identity_text(carol.iid)}/{layout.view_head('mine')}")[0] == 404  # (mutable)
    assert cache.serve(f"{identity_text(alice.iid)}/{layout.obj(alice.get(hello).entry['v'])}")[0] == 404
    assert cache.serve(f"{identity_text(carol.iid)}/coulomb/../x")[0] == 404

    # served from the cache without the origin
    world.fetcher.log.clear()
    assert cache.serve(f"{identity_text(carol.iid)}/{obj}")[0] == 200
    assert not world.fetcher.log

    # carol deletes it: once her head changes, the cache checks and lets it go
    carol.delete(post)
    world.build_publish(carol, "carol")
    agg.check_all()
    assert heads  # (the relay notes when her head changed)
    cache.clock = lambda: world.clock.t + 10
    assert cache.serve(f"{identity_text(carol.iid)}/{obj}")[0] == 404

    # media only when the operator allows it; blocked hashes never
    other = carol.create({"type": POST, "text": "blocked"})
    world.build_publish(carol, "carol")
    agg.blocked.add(carol.get(other).entry["v"])
    assert cache.serve(f"{identity_text(carol.iid)}/{layout.obj(carol.get(other).entry['v'])}")[0] == 404


def test_cache_fetcher_prefers_caches_for_immutable_files(three, net):
    from coulomb import serve

    world, _alice, _bob, carol, _ = three
    agg = _agg(world, ("carol", carol))
    roles = {"/cache": ag.Cache(SigningKey.generate(), agg)}
    agg.check_all()

    class Fetch:  # the cache's address over the in-process server, the rest as before
        def __init__(self):
            self.log = []

        def get(self, url, mutable=False):
            self.log.append(url)
            if url.startswith("https://agg.example/"):
                from coulomb.transport import FetchError

                st, _, body = serve.respond(roles, "GET", url[len("https://agg.example"):])
                if st != 200:
                    raise FetchError(url)
                return body
            return world.fetcher.get(url)

    inner = Fetch()
    f = ag.CacheFetcher(inner, ["https://agg.example/"], {world.url("carol"): carol.iid})
    dave = world.identity("dave")
    dave.follow(carol.iid, [world.url("carol")], [ALL])
    dave.sync(f)
    assert f.hits > 0
    assert any(u == world.url("carol") + layout.view_head("mine") for u in inner.log)  # (heads from the origin)


def test_labels(world):
    mod, alice = world.identity("mod"), world.identity("alice")
    post = alice.create({"type": POST, "text": "x"})
    mod.create(ag.label(post, "spam"))
    mod.create(ag.label(post, "nsfw"))
    other = world.identity("other")
    assert ag.labels_for(mod.store, post) == {"nsfw": [mod.iid], "spam": [mod.iid]}
    mod.create(ag.label(post, "spam", neg=True))
    assert ag.labels_for(mod.store, post) == {"nsfw": [mod.iid]}
    assert ag.labels_for(mod.store, post, labelers={other.iid}) == {}


def test_serving_the_aggregation_roles(three):
    from coulomb import serve

    world, _alice, _bob, carol, _ = three
    with pytest.raises(ValueError, match="trusted set"):
        serve.make_roles(SigningKey.generate(), None, world.fetcher, ("heads",))
    agg = _agg(world, ("carol", carol))
    roles = serve.make_roles(SigningKey.generate(), None, world.fetcher, ("host", "heads", "query", "cache"),
                             agg=agg)
    agg.check_all()
    info = serve.server_info(roles, "https://agg.example/")
    assert info["roles"]["heads"] == "https://agg.example/heads/"
    assert info["aggregate"]["explicit"] == [identity_text(carol.iid)]
    post = carol.create({"type": POST, "text": "via http"})
    world.build_publish(carol, "carol")
    agg.check_all()
    st, _hdrs, body = serve.respond(roles, "GET", f"/c/{identity_text(carol.iid)}/{layout.obj(carol.get(post).entry['v'])}")
    assert st == 200 and decode(body)["text"] == "via http"
    assert serve.respond(roles, "POST", f"/c/{identity_text(carol.iid)}/x")[0] == 405
    a = serve.parse_args(["--roles", "all,heads", "--trust", f"{identity_text(carol.iid)}={world.url('carol')}"])
    assert "heads" in a.roles


def test_query_index_selections_are_links_and_time(three):
    world, alice, *_ = three
    agg = _agg(world, ("alice", alice))
    agg.query = True
    agg.check_all()
    sels = agg.run(lambda: __import__("coulomb.sync").sync.subscriptions(agg.index)[alice.iid]["selections"])
    assert {s.map for s in sels} == {"links", "time"}
    assert Selection("links", b"") in sels and links_prefix("tag", "coulomb")


def test_an_app_reads_through_an_aggregator(three, net):
    """Replies from people not followed come from the query service, are
    verified at their author's site and never imported (so never on my
    pages); syncing goes through the head relay."""
    from microblog.app import App

    world, alice, _bob, carol, hello = three
    reply = carol.create({"type": POST, "text": "a stranger replies", "links": [["reply", hello], ["root", hello]]})
    lie = carol.create({"type": POST, "text": "not a reply"})
    world.build_publish(carol, "carol")
    agg = _agg(world, ("alice", alice), ("carol", carol))
    key = SigningKey.generate()
    heads = net.add("https://agg.example/heads/", ag.Heads(key, agg))
    query = net.add("https://agg.example/query/", ag.Query(key, agg))
    agg.check_all()

    app = App(alice, world.fetcher)
    assert app.view(["post", _ot(hello)])["more"] == []  # (no aggregator)
    app.host.aggregator = {"heads": heads, "query": query, "cache": None, "net": net}
    more = app.view(["post", _ot(hello)])["more"]
    assert [c["id"] for c in more] == [_ot(reply)] and more[0]["text"] == "a stranger replies"
    assert alice.store.entity(reply) is None  # (looked up, not imported)
    # a query service can't make a post a reply: the author's record has to say so
    app._more_cache.clear()
    real = ag.Query.replies

    def lying(self, req):
        out = real(self, req)
        out["items"].append({**out["items"][0], "entity": lie})
        return out

    ag.Query.replies = lying
    try:
        assert [c["id"] for c in app.view(["post", _ot(hello)])["more"]] == [_ot(reply)]
    finally:
        ag.Query.replies = real
    # muting hides them
    app.mute(carol.iid)
    app._more_cache.clear()
    assert app.view(["post", _ot(hello)])["more"] == []
    # a stranger's post on its own
    assert app.stranger_card(reply)["text"] == "a stranger replies"

    # reading through the relay: dave follows carol, and syncs through it
    dave = world.identity("dave")
    dapp = App(dave, world.fetcher)
    dapp.host.aggregator = {"heads": heads, "query": None, "cache": None, "net": net}
    dapp.follow(carol.iid, world.url("carol"))
    assert reply in dapp.sync()[carol.iid].added


def _ot(oid):
    from coulomb.ids import object_text

    return object_text(oid)


def test_services_drop_what_labelers_take_down_and_block_lists(three):
    world, alice, bob, carol, _hello = three
    mod = world.identity("mod")
    post = carol.create({"type": POST, "text": "bad"})
    world.build_publish(carol, "carol")
    mod.create(ag.label(alice.iid, "!takedown"))
    mod.create(ag.label(carol.get(post).entry["v"], "!takedown"))  # (a payload hash: refused by caches)
    mod.create(ag.label(carol.iid, "spam"))  # (not a drop value)
    world.build_publish(mod, "mod")
    t = ag.TrustedSet([(alice.iid, [world.url("alice")]), (carol.iid, [world.url("carol")])],
                      labelers=[(mod.iid, [world.url("mod")])])
    agg = ag.Aggregator(t, world.fetcher)
    cache = ag.Cache(SigningKey.generate(), agg)
    agg.check_all()
    assert set(agg.members) == {carol.iid}
    assert cache.serve(f"{identity_text(carol.iid)}/{layout.obj(carol.get(post).entry['v'])}")[0] == 404
    # a neg label reverses it
    mod.create(ag.label(alice.iid, "!takedown", neg=True))
    world.build_publish(mod, "mod")
    agg.run(agg.refresh_members, True)
    assert set(agg.members) == {alice.iid, carol.iid}

    # a block list
    lid = bob.create(ag.list_record("blocked", "block"))
    bob.create(ag.list_item(lid, carol.iid))
    world.build_publish(bob, "bob")
    blocked = ag.Aggregator(ag.TrustedSet([(carol.iid, [world.url("carol")])], block_lists=[(lid, [world.url("bob")])]),
                            world.fetcher)
    assert blocked.run(blocked.refresh_members, True) == {}
    assert ag.TrustedSet.parse(labelers=[f"{identity_text(mod.iid)}={world.url('mod')}"]).describe()["drop"] == \
        ["!takedown"]


def test_an_app_applies_its_labelers(three):
    from microblog import render
    from microblog.app import App

    world, _alice, _bob, carol, _hello = three
    mod = world.identity("mod")
    spam = carol.create({"type": POST, "text": "buy now"})
    racy = carol.create({"type": POST, "text": "look", "embeds": []})
    fine = carol.create({"type": POST, "text": "fine"})
    world.build_publish(carol, "carol")
    mod.create(ag.label(spam, "spam"))
    mod.create(ag.label(racy, "graphic"))
    mod.create(ag.label(fine, "!warn"))
    mod.create(ag.label(fine, "!warn", neg=True))
    world.build_publish(mod, "mod")

    dave = world.identity("dave")
    app = App(dave, world.fetcher)
    app.follow(carol.iid, world.url("carol"))
    app.sync()
    assert "moderation" not in app.card(spam) and "reportable" not in app.card(spam)
    app.set_labeler(mod.iid, world.url("mod"))
    app.sync()  # (reads mod's labels, privately: mod isn't followed)
    assert mod.iid not in app.following()
    c = app.card(spam)
    assert c["moderation"] == "hide" and c["labels"] == [{"value": "spam", "by": identity_text(mod.iid),
                                                           "action": "hide"}]
    assert c["reportable"]
    assert app.card(racy)["moderation"] == "blur"
    assert "moderation" not in app.card(fine)  # (reversed)

    class L(render.Links):
        def post(self, cid):
            return "#"

        def person(self, c):
            return "#"

        def when(self, t):
            return "now"

        def actions(self, c, tree):
            return ""
    assert "Hidden: spam" in render.card_html(c, L())
    # my own choice of action
    app.set_labeler(mod.iid, actions={"spam": "warn"})
    c = app.card(spam)
    html = render.card_html(c, L())
    assert c["moderation"] == "warn" and "<details class=warn><summary>Warning: spam</summary>" in html
    assert "buy now" in html
    # stopping
    app.set_labeler(mod.iid, on=False)
    assert "moderation" not in app.card(spam)
    # labels on an account apply to its posts
    app.set_labeler(mod.iid, world.url("mod"))
    mod.create(ag.label(carol.iid, "!warn"))
    world.build_publish(mod, "mod")
    app.sync()
    assert app.card(fine)["moderation"] == "warn"
    with pytest.raises(ValueError):
        ag.report(spam, "because")
    assert ag.report(spam, "spam", "note")["reason"] == "spam"


def test_query_answers_carry_proofs(three, net):
    world, alice, _bob, carol, hello = three
    reply = carol.create({"type": POST, "text": "proven", "links": [["reply", hello]]})
    world.build_publish(carol, "carol")
    agg = _agg(world, ("alice", alice), ("carol", carol))
    q = net.add("https://agg.example/query/", ag.Query(SigningKey.generate(), agg))
    agg.check_all()
    plain = call(net, q, "replies", {"target": hello})["items"][0]
    assert "proof" not in plain and not ag.verify_pointer(plain, carol.authority)
    item = call(net, q, "replies", {"target": hello, "proof": True})["items"][0]
    assert item["entity"] == reply and ag.verify_pointer(item, carol.authority)
    assert not ag.verify_pointer(item, alice.authority)  # (someone else's key)
    other = alice.get(hello)
    assert not ag.verify_pointer({**item, "entity": hello}, carol.authority)
    assert not ag.verify_pointer({**item, "entry": other.entry}, carol.authority)
    assert not ag.verify_pointer({**item, "proof": {**item["proof"], "nodes": item["proof"]["nodes"][:-1]}},
                                 carol.authority)


def test_lookups_share_identities_heads_and_nodes(three):
    """A second post by the same stranger costs its own object, not their
    identity and head again."""
    from microblog.app import App

    world, _alice, _bob, carol, _hello = three
    first = carol.create({"type": POST, "text": "one"})
    second = carol.create({"type": POST, "text": "two"})
    world.build_publish(carol, "carol")
    dave = world.identity("dave")
    app = App(dave, world.fetcher)
    world.fetcher.log.clear()
    assert app.stranger_card(first, [world.url("carol")])["text"] == "one"
    assert any(u.endswith("identity.cbor") for u in world.fetcher.log)
    world.fetcher.log.clear()
    assert app.stranger_card(second)["text"] == "two"
    log = world.fetcher.log
    assert not any(u.endswith(("identity.cbor", "head.cbor")) for u in log)
    assert sum("/o/" in u for u in log) == 1 and len(log) <= 3  # (the record; a node or two at most)
    world.fetcher.log.clear()
    app.stranger_card(second)
    assert world.fetcher.log == []  # (all held: nodes and the record are content-addressed)
    # nothing of theirs joins dave's files
    assert not any(identity_text(carol.iid)[3:] in p for p in dave.store.files.list(""))


def test_the_head_relay_carries_its_own_sites_and_followed_ones_that_name_it(three, net):
    """A server's head relay: its own sites whatever their consent (it serves their heads anyway),
    and a site elsewhere that accounts here follow only if that site's identity names the relay
    (`coulomb.heads` among its services). Pings wake the accounts following it."""
    world, alice, bob, carol, _ = three
    followed = []  # (what the web front end says accounts here follow)
    t = ag.TrustedSet(local=lambda: [(bob.iid, [world.url("bob")])], followed=lambda: list(followed))
    agg = ag.Aggregator(t, world.fetcher)
    key = SigningKey.generate()
    relay = net.add("https://relay.example/heads/", ag.Heads(key, agg))
    woke = []
    agg.on_head.append(woke.append)
    assert agg.check_all() == [bob.iid] and woke == [bob.iid]  # (no consent: relayed, not indexed)
    assert agg.indexed == set()

    # carol is followed here, but her identity doesn't name the relay: left alone (an hour)
    followed.append((carol.iid, [world.url("carol")]))
    agg._members_at = None
    assert agg.check_all() == [] and agg.asked_lately(carol.iid)
    assert call(net, relay, "ping", {"iid": carol.iid}) is False
    world.fetcher.log.clear()
    agg.check_all()
    assert not [u for u in world.fetcher.log if u.startswith(world.url("carol"))]

    # she names it: relayed (not indexed, although she consents: only followed here), and her
    # pings come through, waking her followers
    carol.set_services([{"kind": "coulomb.heads", "url": relay["url"], "key": key.public}])
    world.build_publish(carol, "carol")
    agg.unnamed.clear()
    woke.clear()
    assert agg.check_all() == [carol.iid] and woke == [carol.iid] and carol.iid not in agg.indexed
    carol.create({"type": POST, "text": "news"})
    world.build_publish(carol, "carol")
    assert call(net, relay, "ping", {"iid": carol.iid}) is True
    agg.pool.submit(lambda: None).result()
    assert woke == [carol.iid, carol.iid]
    got = call(net, relay, "changes", {"cursor": 0})
    assert {decode(h)["id"] for h in got["heads"]} == {bob.iid, carol.iid}

    # alice isn't followed here: her pings are refused, naming the relay or not
    alice.set_services([{"kind": "coulomb.heads", "url": relay["url"], "key": key.public}])
    world.build_publish(alice, "alice")
    assert call(net, relay, "ping", {"iid": alice.iid}) is False


def test_sources_a_relay_doesnt_carry_are_read_directly_each_time(three, net):
    world, alice, bob, _carol, _ = three
    dave = world.identity("dave")
    dave.follow(alice.iid, [world.url("alice")], [ALL])
    dave.follow(bob.iid, [world.url("bob")], [ALL])
    agg = _agg(world, ("alice", alice))
    relay = net.add("https://relay.example/heads/", ag.Heads(SigningKey.generate(), agg))
    agg.check_all()
    ag.relay_sync(dave.store, net, relay, world.fetcher)
    ag.relay_sync(dave.store, net, relay, world.fetcher)  # (alice's first direct check: then hourly)
    news = bob.create({"type": POST, "text": "bob again"})
    world.build_publish(bob, "bob")
    alice.create({"type": POST, "text": "alice again"})
    world.build_publish(alice, "alice")  # (published, but the relay hasn't looked yet)
    world.fetcher.log.clear()
    out = ag.relay_sync(dave.store, net, relay, world.fetcher)
    assert news in out[bob.iid].added  # (not carried: read as without a relay)
    assert alice.iid not in out and not [u for u in world.fetcher.log if u.startswith(world.url("alice"))]


def test_a_ping_naming_a_head_not_served_yet_is_looked_for_again(three, net, monkeypatch):
    """A GitHub site pings as it commits; Pages serves it a minute or so later: the relay looks
    again a few times, until it's there."""
    world, alice, _bob, _carol, _ = three
    monkeypatch.setattr(ag, "WAKE_EVERY_S", 0)
    agg = _agg(world, ("alice", alice))
    heads = ag.Heads(SigningKey.generate(), agg)
    relay = net.add("https://relay.example/heads/", heads)
    later = []
    heads.later = lambda delay, fn: later.append((delay, fn))
    agg.check_all()
    seq = alice.store.latest_checkpoint(alice.iid)[0]["seq"]
    woke = []
    agg.on_head.append(woke.append)
    assert call(net, relay, "ping", {"iid": alice.iid, "seq": seq + 1}) is True
    agg.pool.submit(lambda: None).result()
    assert woke == [] and [d for d, _ in later] == [ag.PING_WAITS_S[0]]  # (not there yet)
    assert call(net, relay, "ping", {"iid": alice.iid, "seq": seq + 2}) is True  # (a second post meanwhile)
    for text in ("one", "two"):
        alice.create({"type": POST, "text": text})
        world.build_publish(alice, "alice")  # ("Pages" serves both now)
    later.pop()[1]()
    agg.pool.submit(lambda: None).result()
    assert woke == [alice.iid] and later == [] and heads.awaited == {}


def test_a_server_reads_each_relay_once_and_is_woken_by_it(three, net):
    from coulomb.services import Push
    from coulomb.transport import POLITE
    from coulomb_app.relays import Relays

    world, alice, bob, _carol, _ = three
    agg = _agg(world, ("alice", alice), ("bob", bob))
    agg.trusted.local = lambda: [(bob.iid, [world.url("bob")])]  # (bob's site is on the relay's server)
    heads = ag.Heads(SigningKey.generate(), agg, net=net)
    heads.later = lambda delay, fn: fn()
    relay = net.add("https://far.example/heads/", heads)
    push = Push(SigningKey.generate())
    net.add("https://here.example/push/", push)

    class Auth:  # (alice's identity names the relay; bob's doesn't: his server runs one)
        services = ({"kind": "coulomb.heads", "url": relay["url"], "key": relay["key"]},)

    from coulomb.ids import b32

    class Fetch:  # (bob's server says where its relay is)
        def get(self, url, mutable=False):
            assert url == "https://bob.example/.well-known/coulomb.json"
            return ('{"roles": {"heads": "https://far.example/heads/"}, "sites": "https://bob.example/", '
                    f'"key": "{b32(relay["key"])}"}}').encode()

    rel = Relays(net, Fetch(), {"svc": push, "url": "https://here.example/push/"})
    push.on_mailbox.append(rel.woken)
    rel.set_follows("x", {alice.iid: [world.url("alice")], bob.iid: [world.url("bob")]},
                    lambda iid: Auth if iid == alice.iid else None)
    rel.set_follows("y", {alice.iid: [world.url("alice")]}, lambda iid: Auth if iid == alice.iid else None)
    assert list(rel.relays) == [relay["url"]] and rel.followers(alice.iid) == ["x", "y"]
    agg.check_all()
    assert rel.due(active=True) == [relay["url"]]
    assert rel.read(relay["url"]) == set()  # (first sight: nothing to say), and a wake token given
    assert rel.relays[relay["url"]]["watched_at"] and rel.due(active=True) == []

    POLITE.keep(world.url("alice") + "coulomb/x", 0, 200, b"old", {"cache-control": "max-age=600"})
    alice.create({"type": POST, "text": "news"})
    world.build_publish(alice, "alice")
    agg.check_all()  # (the relay sees it, and wakes its watchers: this server)
    assert rel.due(active=False) == [relay["url"]]
    assert rel.read(relay["url"]) == {alice.iid}
    assert POLITE.kept(world.url("alice") + "coulomb/x", 1, False) is None  # (asked for again)
