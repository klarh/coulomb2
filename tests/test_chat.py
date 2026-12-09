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
    assert chat.settings()["message_backup"] is True and app.settings() == {"public_follows": True, "labeling": False,
                                                                       "syndication": {}}
    chat.set_message_backup(False)  # (now in chat's own)
    assert chat.settings() == {"message_backup": False, "rooms_in_list": "all"}
    chat.set_rooms_in_list("to_me")
    assert chat.settings() == {"message_backup": False, "rooms_in_list": "to_me"}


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


def test_chat_without_the_microblog(world):
    """Chat is a part of the identity's app (`coulomb.app.App`), as the
    microblog is: with no microblog it reads, publishes and names people
    without it (not even imported)."""
    import subprocess
    import sys

    code = """
import sys, tempfile, pathlib
sys.path.insert(0, "tests")
from conftest import World
from coulomb.app import App
import chat

w = World(pathlib.Path(tempfile.mkdtemp()))
alice, bob = w.identity("alice"), w.identity("bob")
app = App(alice, w.fetcher)
c = chat.attach(app)
assert app.part(chat.Chat) is c and app.readers == [alice.circles, c]
assert app.people.following() == {} and c.people.name(bob.iid)
app.sync()
alice.build()
app.publish(w.host("alice"))
assert c.conversations() == []
assert not [m for m in sys.modules if m.split(".")[0] == "microblog"], "microblog was imported"
"""
    got = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False)
    assert got.returncode == 0, got.stderr[-2000:]
