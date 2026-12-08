"""Searching on another of my devices (chat.search: ask, answer): a phone
that keeps no index asks the laptop that holds the history; the search and
its answer pass sealed through the identity's inbox service. A device
answers only if it chose to."""

from coulomb.serve import invite_for

from .test_add_device import BASE, client, server


def test_the_phone_searches_on_the_laptop(tmp_path, monkeypatch):
    roles, net, web = server()
    laptop = client(tmp_path / "laptop", web, net)
    a = laptop.create_from_invite("Alice", invite_for(roles, BASE, "alice"))["id"]
    bob = client(tmp_path / "bob", web, net)
    b = bob.create_from_invite("Bob", invite_for(roles, BASE, "bob"))["id"]
    for c, i in ((laptop, a), (bob, b)):
        c.sync(i)
        c.flush()
    alice_id, bob_id = laptop.whoami(a)["identity"], bob.whoami(b)["identity"]
    laptop.follow(a, bob_id, BASE + "s/bob/")
    bob.follow(b, alice_id, BASE + "s/alice/")
    for c, i in ((laptop, a), (bob, b), (laptop, a)):
        c.sync(i)
        c.flush()
    laptop.send_message(a, bob_id, "the meeting is on thursday")
    laptop.flush()

    made = laptop.add_device_code(a, False, False)
    phone = client(tmp_path / "phone", web, net)
    p = phone.join_with_code(made["code"], "phone")["id"]
    req = laptop.device_requests(a)[0]
    laptop.approve_device(a, req["id"], req["request"])
    laptop.flush()
    assert phone.check_grant(p)
    for _ in range(2):  # (each one's delivery key reaches the other)
        phone.sync(p)
        phone.flush()
        laptop.sync(a)
        laptop.flush()

    hosts = phone.search_hosts(p)
    assert len(hosts) == 1 and hosts[0]["wid"] == next(d["wid"] for d in laptop.devices(a) if d["this"])
    phone.set_search_policy(p, False, True, True, None, 10, hosts[0]["wid"], True)  # (no messages indexed here)
    alone = phone.search_messages(p, "thursday", wait=0)  # (the laptop hasn't looked yet)
    assert alone == {"results": [], "more": None, "remote": "unreachable"}

    # (the laptop answers while the phone waits: here, in place of the phone's sleep)
    import coulomb_app.profile as profile_mod

    monkeypatch.setattr(profile_mod.time, "sleep", lambda s: laptop.profile(a).chat.search.collect())
    got = phone.search_messages(p, "thurs")
    assert got["remote"] == "ok"
    assert [(r["kind"], r["text"], r["mine"]) for r in got["results"]] == [
        ("person", "the meeting is on thursday", True)]
    assert got["results"][0]["id"] == bob_id

    # the laptop stops answering: the phone says so, with what it has itself
    laptop.profile(a).chat.search.set_policy(answer=False)
    got = phone.search_messages(p, "thurs", wait=0.6)
    assert got["remote"] == "unreachable" and got["results"] == []
