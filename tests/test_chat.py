"""chat as a projection of an identity alongside microblog: its settings,
and what it adds to the social side's reading."""

from chat import Chat, attach
from coulomb.sync import subscriptions
from microblog.app import App


def test_message_backup_setting_carries_over(world):
    app = App(world.identity("alice"), world.fetcher)
    app._set_setting(message_backup=True)  # (where it was kept when messages were part of microblog)
    chat = Chat(app.host)
    assert chat.settings()["message_backup"] is True
    app.set_public_follows(True)  # (saving microblog's settings keeps it)
    assert chat.settings()["message_backup"] is True and app.settings() == {"labeling": False, "syndication": {},
                                                                      "look": {"defaults": {}, "features_off": []}}
    assert app.host.follows.public()
    chat.set_message_backup(False)  # (now in chat's own)
    assert chat.settings() == {"message_backup": False, "rooms_in_list": "all", "previews": "none",
                               "chat_look": {"math": False, "fit": "original"}}
    chat.set_rooms_in_list("to_me")
    assert chat.settings() == {"message_backup": False, "rooms_in_list": "to_me", "previews": "none",
                               "chat_look": {"math": False, "fit": "original"}}


def test_chat_reads_along_with_follows(world):
    alice = App(world.identity("alice"), world.fetcher)
    bob = App(world.identity("bob"), world.fetcher)
    world.build_publish(bob.repo, "bob")
    alice.follow(bob.me, world.url("bob"), recent_days=7)
    alice.sync()
    without = len(subscriptions(alice.store)[bob.me]["selections"])
    attach(alice)
    alice.sync()
    assert len(subscriptions(alice.store)[bob.me]["selections"]) > without  # (bob's device keys, our tags)


def test_chat_without_the_microblog(tmp_path):
    """Chat is a part of the identity's app (`coulomb.app.App`), as the
    microblog is: with no microblog it reads, publishes and names people
    without it (not even imported)."""
    import subprocess
    import sys

    code = """
import sys, pathlib
sys.path.insert(0, "tests")
from conftest import World
from coulomb.app import App
import chat

w = World(pathlib.Path(sys.argv[1]))
alice, bob = w.identity("alice"), w.identity("bob")
app = App(alice, w.fetcher)
c = chat.attach(app)
assert app.part(chat.Chat) is c and app.readers == [alice.circles, app.follows, app.profiles, c]
assert app.follows.following() == {} and app.name(bob.iid)
app.sync()
alice.build()
app.publish(w.host("alice"))
assert c.conversations() == []

# one to one: whom they follow is the core's (`app.follows`), so no microblog is needed
bob_app = App(bob, w.fetcher)
bc = chat.attach(bob_app)
for a, other, name in ((app, bob, "bob"), (bob_app, alice, "alice")):
    a.repo.dm.ensure_devkeys()
    w.build_publish(a.repo, "alice" if a is app else "bob")
for a, other, name in ((app, bob, "bob"), (bob_app, alice, "alice")):
    a.follows.follow(other.iid, w.url(name), public=False)
    a.sync()
app.profiles.set("Alice")  # (what people are called is the core's too)
c.send_message(bob.iid, "hi, no microblog here")
w.build_publish(alice, "alice")
bob_app.sync()
assert bob_app.name(alice.iid) == "Alice"
assert [m["text"] for m in bc.conversation(alice.iid) if m.get("text")] == ["hi, no microblog here"]
assert not [m for m in sys.modules if m.split(".")[0] == "microblog"], "microblog was imported"
"""
    got = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True, timeout=120, check=False)
    assert got.returncode == 0, got.stderr[-2000:]
