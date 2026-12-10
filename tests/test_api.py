"""The UI's API marks (coulomb_app.api): what's callable is what's marked,
and ids arrive as bytes however the UI or a caller of ours passes them."""

import pytest

from coulomb.ids import identity_text
from coulomb_app import controller
from coulomb_app.api import CircleId, IdentityId, ObjectId, api, api_methods


class Thing:
    @api(needs="post")
    def who(self, identity: IdentityId, reply: ObjectId | None = None, many: list[IdentityId] | None = None):
        return identity, reply, many

    @api(read_only=True, needs="read")
    def circle(self, cid: CircleId):
        return cid

    def hidden(self):
        pass


def test_marks_and_ids(world):
    assert api_methods(Thing) == {"who", "circle"} and api_methods(Thing, read_only=True) == {"circle"}
    assert api_methods(Thing, needs={"read"}) == {"circle"}
    iid = world.identity("alice").iid
    text = identity_text(iid)
    assert Thing().who(f" {text} ", "") == (iid, None, None)  # (blank optional: none)
    assert Thing().who(iid, many=[text, " "]) == (iid, None, [iid])  # (bytes pass; blank items dropped)
    assert Thing().circle("ab" * 16) == bytes.fromhex("ab" * 16)
    with pytest.raises(ValueError):
        Thing().circle("abc")


def test_the_controller_lists_what_is_marked():
    c = controller
    assert {"send_message", "search_policy", "flush"} <= c.PROFILE_METHODS | c.CLIENT_METHODS
    assert "search_policy" in c.READ_ONLY and "send_message" not in c.READ_ONLY
    assert all(hasattr(c.Client, m) for m in c.PROFILE_METHODS | c.CLIENT_METHODS)
