"""The app's social views and actions, headless (coulomb_app over the fake
GitHub): the views are the same data the static pages are rendered from;
posts with images (stripped, stored as the identity's own blobs, published
to its own destination), replies, quotes, likes, reposts, deletes and the
profile; then devices: revoking a lost phone, and recovery with the
recovery key -- replacing the controller from a device, and setting up a
new device when every device is lost."""

import base64
import time

import pytest

from coulomb import layout
from coulomb.ids import parse_object
from coulomb.transport import DirFetcher
from coulomb_app.controller import Client
from tests.fake_github import FakeGitHub
from tests.test_app_controller import LOC, Net, _github_reader, github
from tests.test_media import jpeg, png


def site_text(gh) -> str:
    """Every published page: pages split at content-defined boundaries (random
    record ids), so a few posts may span index.html and an older page."""
    return "\n".join(v.decode() for k, v in gh.files().items() if k.endswith(".html") and not k.startswith("post/"))


def b64(data):
    return base64.b64encode(data).decode()


def setup(tmp_path):
    gh = FakeGitHub()
    net = Net(gh)
    lap = Client(tmp_path / "lap", DirFetcher({}), net)
    made = lap.create("Alice", LOC, [github(gh)], bio="hi")
    lap.flush()
    return gh, net, lap, made["id"], made["recovery"][0]


def test_views_and_actions(tmp_path, monkeypatch):
    gh, _net, lap, a, _rec = setup(tmp_path)
    photo = jpeg(6)
    first = lap.post(a, "a photo #trip", images=[{"data": b64(photo), "alt": "the sea"},
                                                 {"data": b64(png([(b"tEXt", b"where\0home")])), "alt": ""}])
    reply = lap.post(a, "and a reply", reply_to=first)
    quote = lap.post(a, "quoting myself", quote=first)
    lap.like(a, first)
    lap.repost(a, first)
    with pytest.raises(ValueError, match="empty"):
        lap.post(a, "   ")
    with pytest.raises(ValueError, match="only PNG"):
        lap.post(a, "svg", images=[{"data": b64(b"<svg onload=alert(1)>"), "alt": ""}])

    home = lap.view(a, ["home"])
    kinds = [c["kind"] for c in home["cards"]]
    assert kinds == ["repost", "post", "post", "post"] and home["cards"][0]["target"]["id"] == first
    card = next(c for c in home["cards"] if c["id"] == first)
    assert card["counts"] == {"reply": 1, "repost": 1, "like": 1, "react": {"❤️": 1}} and card["liked"] and card["reposted"]
    assert card["tags"] == ["trip"] and card["mine"] and card["url"].startswith(LOC + "post/")
    assert [e["alt"] for e in card["embeds"]] == ["the sea", ""] and all(e["held"] for e in card["embeds"])
    q = next(c for c in home["cards"] if c["id"] == quote)
    assert q["quote"]["id"] == first and "counts" not in q["quote"]
    # images: stripped, our own blobs, published to our own destination like everything else
    stored = base64.b64decode(lap.blob(a, card["embeds"][0]["id"]))
    assert b"GPS" not in stored and stored != photo and stored.endswith(photo[-7:])
    lap.flush()
    site = gh.files()
    obj = layout.obj(parse_object(card["embeds"][0]["id"]))
    assert site[obj] == stored and obj in site[card["url"][len(LOC):]].decode()

    # the post view is the post page's data
    pv = lap.view(a, ["post", first])
    assert pv["focus"]["id"] == first and [r["id"] for r in pv["replies"]] == [reply]
    assert lap.view(a, ["post", reply])["ancestors"][0]["id"] == first
    page = site["post/" + first + ".html"].decode()
    assert "and a reply" in page and "❤️ 1" in page and "1 repost" in page
    assert lap.view(a, ["tags"])["tags"] == [["trip", 1]]
    assert [c["id"] for c in lap.view(a, ["tag", "trip"])["cards"]] == [first]
    feed = lap.view(a, ["feed"])
    ids = [c["id"] for c in home["cards"]]  # only our own posts so far: the feed's newest page is a run of them
    assert feed["cards"] and [c["id"] for c in feed["cards"]] == ids[:len(feed["cards"])]

    # undo, delete
    lap.like(a, first, False)
    lap.repost(a, first, False)
    lap.delete(a, reply)
    card = next(c for c in lap.view(a, ["home"])["cards"] if c["id"] == first)
    assert card["counts"] == {"reply": 0, "repost": 0, "like": 0, "react": {}} and not card["liked"]
    assert lap.view(a, ["post", reply])["focus"]["state"] == "deleted"
    commits = len(gh.commits)
    lap.flush()
    assert "post/" + reply + ".html" in gh.files()  # (its deletion waits for the next round's commit,
    with monkeypatch.context() as m:  # or a while: then in one of its own)
        later = time.time() + 61
        m.setattr("coulomb.repo.time.time", lambda: later)
        lap.flush()
    assert "post/" + reply + ".html" not in gh.files() and len(gh.commits) == commits + 2
    lap.flush()
    assert len(gh.commits) == commits + 2  # (and then nothing)
    # a post leaves only internal files to take out (superseded, linked from nowhere): they wait
    # for the next post's commit, or an hour
    lap.post(a, "and another")
    lap.flush()
    commits = len(gh.commits)
    owed = lap.profile(a).repo.store.get_meta("deletes_owed:" + "github:alice/site@gh-pages/") or []
    assert owed and all(p.startswith(layout.ROOT) for p in owed)
    for wait, more in ((61, 0), (3601, 1)):
        with monkeypatch.context() as m:
            later = time.time() + wait
            m.setattr("coulomb.repo.time.time", lambda later=later: later)
            lap.flush()
        assert len(gh.commits) == commits + more, wait

    # profile, with an avatar (stripped too): the header's (its picture from style.css)
    prof = lap.set_profile(a, "Alice A.", "sailing", avatar=b64(jpeg(1)))
    assert prof["name"] == "Alice A." and prof["avatar"] and lap.whoami(a)["name"] == "Alice A."
    lap.flush()
    index = gh.files()["index.html"].decode()
    assert "Alice A." in index and layout.obj(parse_object(prof["avatar"])) in gh.files()["style.css"].decode()
    assert lap.set_profile(a, remove_avatar=True)["avatar"] is None


def test_revoke_a_lost_phone(tmp_path):
    gh, net, lap, a, _rec = setup(tmp_path)
    phone = Client(tmp_path / "phone", _github_reader(gh), net)
    joined = phone.join(lap.whoami(a)["identity"], LOC, [github(gh)])
    p = joined["id"]
    lap.grant(a, joined["request"], True)
    lap.flush()
    assert phone.check_grant(p)
    # the phone started from the checkpoint (shallow) and still got its keyring: it reads the box
    lap.profile(a).repo.box.put({"type": "note", "text": "for my devices"})
    lap.flush()
    pr = phone.profile(p)
    pr.repo.refresh(pr._home_fetcher(pr.repo))
    assert [i["text"] for _, i in phone.profile(p).repo.box.items()] == ["for my devices"]
    phone.post(p, "from the phone")
    phone.flush()
    devs = lap.devices(a)
    assert [d["label"] for d in devs] == ["first device", "phone"] and devs[0]["this"]
    assert all(d["active"] and d["publisher"] and d["device"] for d in devs)
    with pytest.raises(Exception, match="this device"):
        lap.revoke_device(a, devs[0]["wid"])

    phone_wid = devs[1]["wid"]
    lap.post(a, "before revoking")
    lap.revoke_device(a, phone_wid)
    st = lap.flush()[a]
    assert st["published"], st
    d = next(x for x in lap.devices(a) if x["wid"] == phone_wid)
    assert not d["active"] and not d["publisher"] and d["revoked"]
    # the phone learns it was revoked; what it published before stays
    phone.post(p, "after revoking")
    st = phone.flush()[p]
    assert not st["published"] and not st["retry"] and st["destinations"][0]["error_kind"] == "revoked"
    assert "this device was revoked" in st["summary"]
    site = site_text(gh)
    assert "from the phone" in site and "after revoking" not in site


def test_recover_when_every_device_is_lost(tmp_path):
    gh, net, lap, a, rec = setup(tmp_path)
    ident = lap.whoami(a)["identity"]
    lap.post(a, "written before the loss")
    lap.flush()

    new = Client(tmp_path / "new", _github_reader(gh), net)
    with pytest.raises(Exception, match="recovery key"):
        new.recover(ident, LOC, "00" * 32, [github(gh)])
    assert new.ids() == []  # nothing left behind
    out = new.recover(ident, LOC, rec, [github(gh)])
    r, fresh = out["id"], out["recovery"][0]
    assert len(fresh) == 64 and fresh != rec  # the key used is spent; this one replaces it
    who = new.whoami(r)
    assert who["admin"] and who["publisher"] and who["name"] == "Alice"
    assert any("written before the loss" in c.get("text", "") for c in new.view(r, ["feed"])["cards"])
    new.post(r, "back again")
    assert new.flush()[r]["published"]
    site = site_text(gh)
    assert "back again" in site and "written before the loss" in site
    devs = new.devices(r)
    assert devs[0]["this"] and [d["active"] for d in devs[1:]] == [False]

    # the old laptop (found again, or in a thief's hands) can't publish any more
    lap.post(a, "from the old laptop")
    st = lap.flush()[a]
    assert not st["published"] and st["destinations"][0]["error_kind"] == "revoked"
    assert "from the old laptop" not in site_text(gh)


def test_replace_controller_from_a_phone(tmp_path):
    gh, net, lap, a, rec = setup(tmp_path)
    phone = Client(tmp_path / "phone", _github_reader(gh), net)
    joined = phone.join(lap.whoami(a)["identity"], LOC, [github(gh)])
    p = joined["id"]
    lap.grant(a, joined["request"])  # not an admin
    lap.flush()
    assert phone.check_grant(p) and not phone.whoami(p)["admin"]
    with pytest.raises(PermissionError):
        phone.revoke_device(p, lap.devices(a)[0]["wid"])
    with pytest.raises(Exception, match="recovery key"):
        phone.replace_controller(p, "11" * 32)
    fresh = phone.replace_controller(p, rec)["recovery"][0]
    assert phone.whoami(p)["admin"] and fresh != rec
    with pytest.raises(Exception, match="already used"):  # single use (C.P.2)
        phone.replace_controller(p, rec)
    phone.post(p, "the phone is in charge")
    st = phone.flush()[p]
    assert st["published"], st
    assert "the phone is in charge" in site_text(gh)
    lap.post(a, "laptop again")
    assert not lap.flush()[a]["published"]
