"""Direct messages, the static tier (design C.B.7): the ratchet's properties;
messages between identities with several devices each (Sesame fan-out);
revocation; session reset; groups; history transfer and backup; nothing
readable published."""

import random

import pytest

from chat.history import of as history
from coulomb import hpke, mlkem, ratchet, x25519
from coulomb.dm import DEVKEYS, RESET, UNOPENED, WEEK_MS, DMError, Messenger
from coulomb.sync import ALL

from .test_multidevice import join

# --- the ratchet ---------------------------------------------------------------------------


def pair():
    ik_a, ik_b, spk, pq = x25519.generate(), x25519.generate(), x25519.generate(), mlkem.generate()
    bundle = {"ik": x25519.public(ik_b), "spk": [b"s", x25519.public(spk)], "pqspk": [b"p", mlkem.public(pq)]}
    a = ratchet.initiate(ik_a, b"A" * 16, b"B" * 16, bundle)
    b = ratchet.respond(ik_b, spk, pq, a["init"], b"B" * 16)
    return a, b


def send(s, pt, ad=b""):
    s, h, c = ratchet.encrypt(s, pt, ad)
    return s, (h, c)


def test_ratchet_out_of_order_replies_and_healing():
    a, b = pair()
    msgs = []
    for i in range(6):
        a, m = send(a, b"m%d" % i)
        msgs.append(m)
    order = list(range(6))
    random.Random(1).shuffle(order)
    got = []
    for i in order:
        b, pt = ratchet.decrypt(b, *msgs[i])
        got.append(pt)
    assert sorted(got) == [b"m%d" % i for i in range(6)] and b["skipped"] == []
    assert a["init"] is not None  # sent with every message until a reply
    b, m = send(b, b"reply")
    a, pt = ratchet.decrypt(a, *m)
    assert pt == b"reply" and a["init"] is None
    # each round trip is a DH ratchet step: new keys on both sides
    keys = set()
    for _ in range(3):
        a, m = send(a, b"x")
        b, _ = ratchet.decrypt(b, *m)
        b, m = send(b, b"y")
        a, _ = ratchet.decrypt(a, *m)
        keys.add(a["rk"])
    assert len(keys) == 3
    # a message from a skipped earlier chain still opens after the ratchet moved on
    a, late = send(a, b"late")
    a, m = send(a, b"later")
    b, _ = ratchet.decrypt(b, *m)
    b, m = send(b, b"z")
    a, _ = ratchet.decrypt(a, *m)
    a, m = send(a, b"new chain")
    b, _ = ratchet.decrypt(b, *m)
    assert ratchet.decrypt(b, *late)[1] == b"late"


def test_ratchet_rejects_and_ignores():
    a, b = pair()
    a, (h, c) = send(a, b"secret", b"ad")
    with pytest.raises(ratchet.RatchetError):
        ratchet.decrypt(b, h, c[:-1] + bytes([c[-1] ^ 1]), b"ad")
    with pytest.raises(ratchet.RatchetError):
        ratchet.decrypt(b, h, c, b"other ad")  # bound to the record it's in
    other, _ = pair()
    other, (h2, c2) = send(other, b"x")
    assert ratchet.decrypt(b, h2, c2) is None  # another session's slot: not ours, state unchanged
    for _ in range(ratchet.MAX_SKIP + 2):
        a, m = send(a, b"spam")
    with pytest.raises(ratchet.RatchetError, match="too many"):
        ratchet.decrypt(b, *m)
    b, pt = ratchet.decrypt(b, h, c, b"ad")  # the failures changed nothing
    assert pt == b"secret"
    with pytest.raises(ratchet.RatchetError):
        ratchet.encrypt(ratchet.respond(*_bob_keys()), b"x")


def _bob_keys():
    ik_a, ik_b, spk, pq = x25519.generate(), x25519.generate(), x25519.generate(), mlkem.generate()
    bundle = {"ik": x25519.public(ik_b), "spk": [b"s", x25519.public(spk)], "pqspk": [b"p", mlkem.public(pq)]}
    init = ratchet.initiate(ik_a, b"A" * 16, b"B" * 16, bundle)["init"]
    return ik_b, spk, pq, init, b"B" * 16


# --- messages between identities ----------------------------------------------------------


def friends(world, *names):
    repos = {n: world.identity(n) for n in names}
    for n, r in repos.items():
        r.dm.ensure_devkeys()
        world.build_publish(r, n)
    for n, r in repos.items():
        for m, o in repos.items():
            if m != n:
                r.follow(o.iid, [world.url(m)], [ALL], private=True)
        r.sync(world.fetcher)
    return repos


def deliver(world, sender, name, *readers):
    world.build_publish(sender, name)
    for r in readers:
        r.sync(world.fetcher)


def texts(repo, conv):
    return [x["inner"].get("text") for x in history(repo).messages(conv) if x["inner"]["type"] == "note"]


def note(text):
    return {"type": "note", "text": text}


def published(world, name) -> bytes:
    return b"".join(p.read_bytes() for p in (world.tmp / "hosts" / name).rglob("*") if p.is_file())


def test_conversation_between_two_identities(world):
    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    eid = a.dm.send(b.iid, note("hi bob"))
    rec = a.get(eid).record
    assert len(rec["seal"]["ratchet"]) == 1 and "i" in rec["seal"]["ratchet"][0]
    deliver(world, a, "alice", b)
    assert [x["inner"]["text"] for x in b.dm.receive([a.iid])] == ["hi bob"]
    assert b.dm.receive([a.iid]) == []  # read once
    b.dm.send(a.iid, note("hi alice"))
    deliver(world, b, "bob", a)
    a.dm.receive([b.iid])
    a.dm.send(b.iid, note("how are you?"))
    deliver(world, a, "alice", b)
    b.dm.receive([a.iid])
    assert texts(a, b.iid) == texts(b, a.iid) == ["hi bob", "hi alice", "how are you?"]
    # the init stops once the reply arrived; the tag is the pair's, nothing names bob or says a word
    last = a.get(a.items.last()["id"]).record
    assert "i" not in last["seal"]["ratchet"][0]
    assert last["tag"] == b.dm.tag(a.iid, a.clock() // WEEK_MS) and last["tag"] != a.box.self_tag()
    blob = published(world, "alice")
    assert b"how are you" not in blob and b.iid not in blob
    # a third identity sees the records but can't tell whom they're for, or open them
    with pytest.raises(DMError):
        a.dm.send(a.iid, note("me"))


def test_history_reads_by_the_page(world):
    """A conversation is read a page at a time, newest first, by (at, id)
    cursors; history kept in the sealed state before `dmlog` moves into it."""
    from coulomb.codec import encode

    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    for i in range(7):
        a.dm.send(b.iid, note(f"m{i}"))
    deliver(world, a, "alice", b)
    b.dm.receive([a.iid])

    def words(items):
        return [x["inner"]["text"] for x in items if x["inner"]["type"] == "note"]

    got, more = history(b).page(a.iid, 3)
    assert words(got) == ["m4", "m5", "m6"] and more
    first = (got[0]["at"], got[0]["id"])
    older, more = history(b).page(a.iid, 3, before=first)
    assert words(older) == ["m1", "m2", "m3"] and more
    oldest, more = history(b).page(a.iid, 3, before=(older[0]["at"], older[0]["id"]))
    assert words(oldest) == ["m0"] and not more
    # what's shown, refreshed: from the oldest shown up, and whether there's more before it
    shown, more = history(b).page(a.iid, 100, after=(older[0]["at"], older[0]["id"]))
    assert words(shown) == [f"m{i}" for i in range(1, 7)] and more
    # the history as it was kept before: in the sealed state, moved out on first read
    items = list(reversed(b.items.newest(10_000)))
    old = {**b.dm.st, "history": items, "seen": {}, "refs": {x["ref"].hex(): 1 for x in items if x.get("ref")}}
    b._forget_items()
    path = b.private_dir / "items.sqlite"
    for f in b.private_dir.glob("items.sqlite*"):
        f.unlink()
    if (b.private_dir / "dm.sealed").exists():
        (b.private_dir / "dm.sealed").write_bytes(b.vault.seal(encode(old), b"coulomb/dm"))
    else:
        (b.private_dir / "dm.cbor").write_bytes(encode(old))
    b._dm = m = Messenger(b)
    assert "history" not in m.st and path.exists()
    assert words(history(b).page(a.iid, 3)[0]) == ["m4", "m5", "m6"]
    assert words(history(b).messages(a.iid)) == [f"m{i}" for i in range(7)]
    assert all(b.items.marked("refs", x["ref"]) for x in items if x.get("ref"))


def test_history_from_a_dm_log_file(world):
    """History kept in `dm.sqlite` (before `items`) moves into the items
    file, with its sets (kept under the same key), and is shown as before."""
    import hashlib
    import hmac
    import sqlite3

    from coulomb.codec import encode

    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    for i in range(4):
        a.dm.send(b.iid, note(f"m{i}"))
    deliver(world, a, "alice", b)
    b.dm.receive([a.iid])
    history(b).mark_read(a.iid)
    items = list(reversed(b.items.newest(10_000)))
    assert len(items) >= 4
    hk = b.dm.st["hk"]

    def h(v):
        return hmac.new(hk, encode(v), hashlib.sha256).digest()[:16]

    vault = b.private_vault
    b._forget_items()
    from coulomb.items import drop

    drop(b.private_dir / "items.sqlite")  # (its files too: as before `items`)
    db = sqlite3.connect(str(b.private_dir / "dm.sqlite"))
    db.executescript("""
    CREATE TABLE items(seq INTEGER PRIMARY KEY AUTOINCREMENT, id BLOB NOT NULL UNIQUE, conv BLOB NOT NULL,
      at INTEGER NOT NULL, kind INTEGER NOT NULL, content INTEGER NOT NULL, mine INTEGER NOT NULL, ref BLOB,
      tgt BLOB, sender BLOB, deleted INTEGER NOT NULL DEFAULT 0, backed INTEGER NOT NULL DEFAULT 0,
      data BLOB NOT NULL);
    CREATE TABLE convs(conv BLOB PRIMARY KEY, at INTEGER NOT NULL, data BLOB NOT NULL);
    CREATE TABLE marks(set_ TEXT NOT NULL, h BLOB NOT NULL, v BLOB, PRIMARY KEY(set_, h)) WITHOUT ROWID;
    """)
    for x in items:
        data = encode(x)
        db.execute("INSERT INTO items(id, conv, at, kind, content, mine, ref, deleted, backed, data) "
                   "VALUES(?,?,?,0,1,0,?,0,1,?)", (h(x["id"]), h(x["conv"]), x["at"], h(x.get("ref")),
                                                   vault.seal(data, b"coulomb/dm-log") if vault else data))
        if x.get("ref"):
            db.execute("INSERT INTO marks VALUES('refs', ?, NULL)", (h(x["ref"]),))
    db.execute("INSERT INTO marks VALUES('index', ?, ?)", (b"below", (1).to_bytes(8, "big")))
    db.commit()
    db.close()

    assert [x["inner"]["text"] for x in history(b).page(a.iid, 10)[0]] == [f"m{i}" for i in range(4)]
    assert not (b.private_dir / "dm.sqlite").exists() and b.items.marks("index") == 0
    assert all(b.items.marked("refs", x["ref"]) for x in items if x.get("ref"))
    assert b.items.unbacked(10) == []
    # (a message that arrives again by another path is still kept once)
    assert not b.dm._remember(b"x" * 16, a.iid, a.iid, b"w", 1, note("again"), ref=items[-1]["ref"])


def test_every_device_of_both_identities(world):
    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    phone = join(world, a, "phone")
    phone.pull(world.fetcher)
    phone.follow(b.iid, [world.url("bob")], [ALL])
    phone.sync(world.fetcher)
    phone.dm.ensure_devkeys()
    world.build_publish(phone, "alice")
    a.pull(world.fetcher)
    world.build_publish(a, "alice")
    b.sync(world.fetcher)
    assert len(b.dm.devkeys(a.iid)) == 2

    b.dm.send(a.iid, note("to both of alice's devices"))
    deliver(world, b, "bob", a, phone)
    assert [x["inner"]["text"] for x in a.dm.receive([b.iid])] == ["to both of alice's devices"]
    assert [x["inner"]["text"] for x in phone.dm.receive([b.iid])] == ["to both of alice's devices"]
    # what the laptop sends, the phone has too (a slot for each of our own other devices)
    eid = a.dm.send(b.iid, note("from the laptop"))
    assert len(a.get(eid).record["seal"]["ratchet"]) == 2
    deliver(world, a, "alice", b)
    phone.pull(world.fetcher)
    phone.dm.receive([b.iid])
    b.dm.receive([a.iid])
    assert texts(phone, b.iid) == texts(b, a.iid) == texts(a, b.iid)

    # revoking the phone: no slot for it from then on, from either side
    a.revoke_device(phone.keys["wid"])
    deliver(world, a, "alice", b)
    assert len(b.dm.devkeys(a.iid)) == 1
    eid = b.dm.send(a.iid, note("after the phone was lost"))
    assert len(b.get(eid).record["seal"]["ratchet"]) == 1
    deliver(world, b, "bob", a, phone)
    assert [x["inner"]["text"] for x in a.dm.receive([b.iid])] == ["after the phone was lost"]
    assert phone.dm.receive([b.iid]) == []


def test_a_device_that_lost_its_sessions_resets(world):
    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    a.dm.send(b.iid, note("one"))
    deliver(world, a, "alice", b)
    b.dm.receive([a.iid])
    b.dm.send(a.iid, note("two"))
    deliver(world, b, "bob", a)
    a.dm.receive([b.iid])

    # bob's device loses its sessions (its prekeys and history survive in this test)
    b.dm.st["sessions"] = {}
    a.dm.send(b.iid, note("lost"))
    deliver(world, a, "alice", b)
    assert b.dm.receive([a.iid]) == []  # unreadable: bob starts a new session with a reset
    assert b.items.last()["inner"]["type"] == RESET
    lost = b.dm.unopened(a.iid)
    assert len(lost) == 1  # shown as not opened, not dropped
    assert UNOPENED in [x["inner"]["type"] for x in history(b).messages(a.iid)]
    deliver(world, b, "bob", a)
    got = a.dm.receive([b.iid])
    assert [x["inner"]["type"] for x in got] == [RESET]  # it names "lost": alice's device sends it again
    a.dm.send(b.iid, note("again"))  # on the new session
    deliver(world, a, "alice", b)
    got = b.dm.receive([a.iid])
    assert [x["inner"]["text"] for x in got] == ["lost", "again"]
    assert got[0]["id"] == lost[0]["id"]  # kept as the original, in its place
    assert b.dm.unopened() == []
    assert UNOPENED not in [x["inner"]["type"] for x in history(b).messages(a.iid)]
    b.dm.receive([a.iid])  # (the first copy still doesn't open: it's passed over, not shown again)
    assert b.dm.unopened() == [] and b.dm.health(a.iid)["state"] == "ok"


def test_prekeys_rotate_weekly_and_old_ones_still_answer(world):
    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    first = b.dm.st["spk"][0][0]
    world.clock.t += WEEK_MS + 1
    b.dm.ensure_devkeys()
    assert b.dm.st["spk"][0][0] != first and [x[0] for x in b.dm.st["spk"]][1] == first
    assert len([e for e in [b.get(b.dm.st["devkeys"])] if e.record["type"] == DEVKEYS]) == 1
    a.dm.send(b.iid, note("to the old prekey"))  # alice hasn't seen the rotation
    deliver(world, a, "alice", b)
    assert [x["inner"]["text"] for x in b.dm.receive([a.iid])] == ["to the old prekey"]


def test_groups(world):
    r = friends(world, "alice", "bob", "carol")
    a, b, c = r["alice"], r["bob"], r["carol"]
    gid = a.dm.create_group([b.iid, c.iid], "trip")
    deliver(world, a, "alice", b, c)
    b.dm.receive([a.iid, c.iid])
    c.dm.receive([a.iid, b.iid])
    assert gid in b.dm.st["groups"] and gid in c.dm.st["groups"]
    a.dm.send_group(gid, note("hello group"))
    deliver(world, a, "alice", b, c)
    b.dm.receive([a.iid, c.iid])
    c.dm.receive([a.iid, b.iid])
    b.dm.send_group(gid, note("hi from bob"))
    deliver(world, b, "bob", a, c)
    a.dm.receive([b.iid, c.iid])
    c.dm.receive([a.iid, b.iid])
    assert texts(a, gid) == texts(b, gid) == texts(c, gid) == ["hello group", "hi from bob"]

    a.dm.remove_member(gid, c.iid)
    deliver(world, a, "alice", b, c)
    b.dm.receive([a.iid, c.iid])
    c.dm.receive([a.iid, b.iid])
    assert c.iid not in b.dm.st["groups"][gid]["members"]
    a.dm.send_group(gid, note("without carol"))
    deliver(world, a, "alice", b, c)
    b.dm.receive([a.iid, c.iid])
    c.dm.receive([a.iid, b.iid])
    assert texts(b, gid)[-1] == "without carol" and "without carol" not in texts(c, gid)
    assert c.dm.static_groups() == []  # carol was told she's out
    assert [x["inner"]["removed"] for x in history(c).messages(gid) if x["inner"]["type"] == "coulomb.mls-members@1"
            and x["inner"]["removed"]] == [[c.iid]]

    # bob adds carol back; then leaves, telling the others
    b.dm.add_member(gid, c.iid)
    deliver(world, b, "bob", a, c)
    a.dm.receive([b.iid, c.iid])
    c.dm.receive([a.iid, b.iid])
    assert [g["members"] for g in c.dm.static_groups()] == [sorted([a.iid, b.iid, c.iid])]
    b.dm.leave_static(gid)
    assert b.dm.static_groups() == []
    deliver(world, b, "bob", a, c)
    a.dm.receive([b.iid, c.iid])
    c.dm.receive([a.iid, b.iid])
    assert a.dm.static_groups()[0]["members"] == sorted([a.iid, c.iid]) == c.dm.static_groups()[0]["members"]
    c.dm.send_group(gid, note("just us two"))
    deliver(world, c, "carol", a, b)
    a.dm.receive([b.iid, c.iid])
    b.dm.receive([a.iid, c.iid])
    assert texts(a, gid)[-1] == "just us two" and "just us two" not in texts(b, gid)
    # a former member can't change the group any more
    b.dm.st["groups"][gid] = {**b.dm.st["groups"][gid], "removed": False, "members": sorted([a.iid, b.iid, c.iid])}
    b.dm.add_member(gid, b.iid)  # (no-op: already "in")
    b.dm._announce({**b.dm.st["groups"][gid], "v": 99}, [a.iid])
    deliver(world, b, "bob", a)
    a.dm.receive([b.iid, c.iid])
    assert a.dm.static_groups()[0]["members"] == sorted([a.iid, c.iid])


def test_history_transfer_and_backup(world):
    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    b.dm.send(a.iid, note("before the phone"))
    deliver(world, b, "bob", a)
    a.dm.receive([b.iid])

    # transfer at grant time: sealed to the new device's delivery key, read once
    phone = join(world, a, "phone")
    a.dm.transfer_history(phone.keys["wid"], phone.device_request()["dbox"])
    world.build_publish(a, "alice")
    phone.pull(world.fetcher)
    old_dbox = phone.keys["dbox"]
    assert phone.dm.import_transfer() == 1 and texts(phone, b.iid) == ["before the phone"]
    assert phone.keys["dbox"] != old_dbox  # rotated: the transfer can't be opened again
    assert phone.dm.st["gaps"][0][0] == 0  # (and what's older than the transfer: asked of our devices)
    assert phone.dm.devkeys(phone.iid)[phone.keys["wid"]]["dbox"] == hpke.xwing_public(phone.keys["dbox"])

    # backup in the box: any device of ours reads it
    a.dm.backup()
    world.build_publish(a, "alice")
    laptop2 = join(world, a, "laptop2")
    laptop2.pull(world.fetcher)
    assert Messenger(laptop2).restore() == 1


def rotate_box(repo):
    repo._rotate_box(lambda box: repo._publish_authority(box=box))


def test_box_key_rotation_doesnt_hide_unread_messages(world):
    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    b.dm.receive([a.iid])  # bob has seen alice's first box key
    # the reader rotates after the message was sent: found under the authority's "prev"
    a.dm.send(b.iid, note("before bob's rotation"))
    deliver(world, a, "alice", b)
    old = b.dm.tag(a.iid, a.clock() // WEEK_MS)
    rotate_box(b)
    assert b.authority.box["prev"][0] == 1 and b.dm.tag(a.iid, a.clock() // WEEK_MS) != old
    assert [x["inner"]["text"] for x in b.dm.receive([a.iid])] == ["before bob's rotation"]
    # the sender rotates twice before the reader syncs: the reader remembers the key it saw
    world.build_publish(b, "bob")
    a.sync(world.fetcher)
    a.dm.send(b.iid, note("before alice's rotations"))
    rotate_box(a)
    rotate_box(a)
    assert a.authority.box["prev"][0] == 2
    deliver(world, a, "alice", b)
    assert [x["inner"]["text"] for x in b.dm.receive([a.iid])] == ["before alice's rotations"]
    # and new messages use the new pair tag both ways
    b.dm.send(a.iid, note("after"))
    deliver(world, b, "bob", a)
    assert [x["inner"]["text"] for x in a.dm.receive([b.iid])] == ["after"]
    assert texts(a, b.iid) == texts(b, a.iid)
    # remembered keys are dropped once the window has passed
    world.clock.t += 6 * WEEK_MS
    b.dm.tags(a.iid)
    assert sorted(b.dm.st["boxes"][a.iid.hex()]) == ["2", "3"]



def test_messaging_needs_device_keys(world):
    a = world.identity("alice")
    b = world.identity("bob")
    world.build_publish(a, "alice")
    world.build_publish(b, "bob")
    a.follow(b.iid, [world.url("bob")], [ALL])
    a.sync(world.fetcher)
    with pytest.raises(DMError, match="device keys"):
        a.dm.send(b.iid, note("x"))


# --- the microblog app --------------------------------------------------------------------


def test_microblog_messages_over_windowed_follows(world):
    from chat import attach
    from microblog.app import App

    alice = App(world.identity("alice"), world.fetcher)
    bob = App(world.identity("bob"), world.fetcher)
    achat, bchat = attach(alice), attach(bob)
    for app, name in ((alice, "alice"), (bob, "bob")):
        app.set_profile(name.title())
        app.repo.dm.ensure_devkeys()
        world.build_publish(app.repo, name)
    alice.follow(bob.me, world.url("bob"), recent_days=7)  # selective: only the tags of our pair
    bob.follow(alice.me, world.url("alice"), recent_days=7)
    alice.sync()
    bob.sync()
    with pytest.raises(ValueError, match="empty"):
        achat.send_message(bob.me, "  ")
    achat.send_message(bob.me, "hello, privately")
    world.build_publish(alice.repo, "alice")
    bob.sync()
    assert [m["text"] for m in bchat.conversation(alice.me)] == ["hello, privately"]
    assert bchat.conversations()[0]["name"] == "Alice" and bchat.conversations()[0]["last"] == "hello, privately"
    bchat.send_message(alice.me, "got it")
    world.build_publish(bob.repo, "bob")
    alice.sync()
    conv = achat.conversation(bob.me)
    assert [(m["mine"], m["text"]) for m in conv] == [(True, "hello, privately"), (False, "got it")]
    # a reader without the pair's keys (carol follows alice) holds nothing she can place or open
    carol = App(world.identity("carol"), world.fetcher)
    carol.follow(alice.me, world.url("alice"))
    carol.sync()
    assert attach(carol).conversations() == []


def _gap_round(world, a, phone):
    phone.dm.fill_gaps()
    world.build_publish(phone, "alice")
    a.pull(world.fetcher)
    a.dm.fill_gaps()
    world.build_publish(a, "alice")
    phone.pull(world.fetcher)


def test_history_between_our_devices(world, monkeypatch):
    """A device that lacks history (new, or away past what relays and inboxes
    keep) asks our other devices in the box; they fill it in, sealed to that
    device alone, a few fills at a time; it deletes them and rotates its key."""
    import coulomb.dm as dm
    from coulomb.dm import GAP_ASK, GAP_FILL

    monkeypatch.setattr(dm, "TRANSFER_MAX", 1500)
    monkeypatch.setattr(dm, "GAP_CHUNKS", 2)
    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    for i in range(12):
        world.clock.t += 1000
        b.dm.send(a.iid, note(f"zebra {i} " + "x" * 300))
    deliver(world, b, "bob", a)
    a.dm.receive([b.iid])
    assert len(texts(a, b.iid)) == 12

    phone = join(world, a, "phone")  # (after those were sent: none of them sealed to it)
    phone.pull(world.fetcher)
    phone.dm.ensure_devkeys()
    world.build_publish(phone, "alice")
    a.pull(world.fetcher)
    old_dbox = phone.keys["dbox"]
    phone.dm.want_history(0, world.clock.t + 1)
    rounds = 0
    while phone.dm.st.get("gaps") or phone.dm.st.get("ask"):
        _gap_round(world, a, phone)
        rounds += 1
        assert b"zebra" not in published(world, "alice")  # (the asks in the box, the fills to the phone: sealed)
        assert rounds < 10
    assert texts(phone, b.iid) == texts(a, b.iid) and rounds > 2  # (a few fills at a time)
    assert phone.keys["dbox"] != old_dbox  # (rotated: the fills can't be opened again)
    world.build_publish(phone, "alice")
    a.pull(world.fetcher)
    assert not a.box.items(GAP_ASK)  # (its ask gone once every device sent all it had)
    left = [k for k, _ in a.store.range("time", *dm.prefix_range(dm.time_prefix(GAP_FILL)), owner=a.iid)
            if a.store.entity(dm.entity_of_key(k)).live]
    assert left == []


def test_away_asks_for_what_it_missed(world):
    from coulomb.dm import AWAY_MS, GAP_MARGIN_MS

    r = friends(world, "alice", "bob")
    a, b = r["alice"], r["bob"]
    phone = join(world, a, "phone")
    phone.pull(world.fetcher)
    phone.dm.ensure_devkeys()
    world.build_publish(phone, "alice")
    a.pull(world.fetcher)
    phone.dm.st["synced_at"] = last = world.clock.t
    world.clock.t += AWAY_MS + 1
    phone.dm.sync([b.iid])
    back = phone.dm.st["away"]["to"]
    assert phone.dm.st["gaps"] == [[last - GAP_MARGIN_MS, back]] and phone.dm.st["ask"]
    phone.dm.want_history(last - 5 * GAP_MARGIN_MS, last)  # (overlapping: one range)
    assert phone.dm.st["gaps"] == [[last - 5 * GAP_MARGIN_MS, back]]
