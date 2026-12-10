"""An account's archive: everything it made, in a form that outlives the
version that made it.

An upgrade that changes how content is signed, addressed or encrypted
doesn't convert old data in place. The old version exports each account's
archive, and the new one imports it into a new account on whichever server
or device holds it. The archive is plain data that names no suite, key or
storage layout, so exporter and importer each know only their own version
and the archive format, never each other.

A file is CBOR:
    {"format": "coulomb-archive@1", "kdf": {"kdf": "pbkdf2-sha256", "salt",
     "iterations"}, "sealed": coulomb.vault seal (CV1) of the content's CBOR,
     under the key the passphrase derives}
and the content (ids are the old version's text forms, c1i… / c1o…):
    {"format", "made": ms, "by": "coulomb <version>",
     "identity", "locations": [...],
     "profile": {"name", "bio", "avatar"?: bytes},
     "posts": [{"id", "at", "text", "reply_to"?, "quote"?, "circle"?: id,
                "images": [{"data", "alt"}]}],          oldest first
     "likes": [{"target", "at"}], "reposts": [...], "reacts": [{"target", "key", "at"}],
     "drafts": [{"text", "reply_to"?, "quote"?}],
     "follows": [{"identity", "location", "muted"}], "public_follows": bool,
     "labelers": [{"identity", "location", "actions"}], "settings": {"labeling", "syndication"},
     "circles": [{"id", "name", "kind", "members": [identity], "admins": [identity]}],
     "messages": [history item: {"id", "conv", "from", "at", "inner", ...}]}

Importing makes everything again as the new account, at the times it was
first made, and maps old ids to new: the account's own (`moved`, kept in
its box) and, given `known`, other accounts' that moved already (a
server's map: `coulomb_app.hosted`). What points at something that hasn't
moved yet waits (`pending`), and `relink` fixes it when it has.
"""

from __future__ import annotations

import hashlib
import os
from contextlib import contextmanager

from coulomb import __version__
from coulomb.codec import decode, encode
from coulomb.ids import (
    entity_of_key,
    identity_text,
    object_text,
    parse_identity,
    parse_object,
    prefix_range,
)
from coulomb.index import time_prefix
from coulomb.vault import Vault, VaultError

FORMAT = "coulomb-archive@1"
KDF_ITERATIONS = 600_000
AAD = b"coulomb-archive@1"
MOVED = "coulomb.moved@1"  # in the box: {"from": old identity, "made", "ids": [[old, new]], "pending": [...]}
ARCHIVE_MAX = 1 << 30


class ArchiveError(ValueError):
    pass


# --- the file ------------------------------------------------------------------------------


def _key(passphrase: str, kdf: dict) -> bytes:
    if kdf.get("kdf") != "pbkdf2-sha256":
        raise ArchiveError("this archive is locked in a way this version doesn't know")
    return hashlib.pbkdf2_hmac("sha256", passphrase.encode(), bytes.fromhex(kdf["salt"]), int(kdf["iterations"]), 32)


def seal(content: dict, passphrase: str) -> bytes:
    if len(passphrase) < 8:
        raise ArchiveError("use a passphrase of at least 8 characters")
    kdf = {"kdf": "pbkdf2-sha256", "salt": os.urandom(16).hex(), "iterations": KDF_ITERATIONS}
    return encode({"format": FORMAT, "kdf": kdf, "sealed": Vault(_key(passphrase, kdf)).seal(encode(content), AAD)})


def unseal(data: bytes, passphrase: str) -> dict:
    try:
        outer = decode(bytes(data), ARCHIVE_MAX)
    except ValueError:
        raise ArchiveError("not a coulomb archive") from None
    if not isinstance(outer, dict) or outer.get("format") != FORMAT:
        raise ArchiveError(f"not a {FORMAT} (made by another version: {outer.get('format')!r})"
                           if isinstance(outer, dict) and "format" in outer else "not a coulomb archive")
    try:
        content = decode(Vault(_key(passphrase, outer["kdf"])).unseal(outer["sealed"], AAD), ARCHIVE_MAX)
    except VaultError:
        raise ArchiveError("wrong passphrase") from None
    if not isinstance(content, dict) or content.get("format") != FORMAT:
        raise ArchiveError("a damaged archive")
    return content


# --- export --------------------------------------------------------------------------------


def _mine(repo, type_: str):
    """This identity's live entities of a type, oldest first."""
    out = []
    for k, _ in repo.store.range("time", *prefix_range(time_prefix(type_)), owner=repo.iid):
        e = repo.store.entity(entity_of_key(k))
        if e is not None and e.live and e.type == type_ and e.record is not None:
            out.append(e)
    return sorted(out, key=lambda e: (e.created or 0, e.id))


def _oid(x) -> str | None:
    return object_text(x) if isinstance(x, bytes) else None


def export(profile) -> dict:
    """The account's archive content (Profile: its app and repo, opened)."""
    from microblog.app import HEART
    from microblog.schema import LIKE, POST, REACT, REPOST, first_oid

    app, repo = profile.app, profile.repo
    me = repo.iid
    prof = app.profile_of(me)
    avatar = app.blob(parse_object(prof["avatar"])) if prof.get("avatar") else None

    def images(inner, get):
        return [{"data": data, "alt": m.get("alt") or ""} for m in inner.get("embeds") or []
                if isinstance(m.get("id"), bytes) and (data := get(m)) is not None]

    posts = []
    for e in _mine(repo, POST):
        r = e.record
        posts.append({"id": object_text(e.id), "at": e.created or 0, "text": r.get("text") or "",
                      "reply_to": _oid(first_oid(r, "reply")), "quote": _oid(first_oid(r, "quote")),
                      "images": images(r, lambda m: app.blob(m["id"]))})
    cp = app.circle_posts
    idx = cp.index()
    from coulomb.circle import APP as CIRCLE

    for x in repo.items.newest(1 << 30, CIRCLE):
        rec = idx["posts"].get(x["id"])
        if rec is None or rec["author"] != me:
            continue
        eid = x["id"]
        inner = rec["inner"]
        posts.append({"id": object_text(eid), "at": rec["created"] or 0, "text": inner.get("text") or "",
                      "reply_to": _oid(first_oid(inner, "reply")), "quote": _oid(first_oid(inner, "quote")),
                      "circle": rec["cid"].hex(), "images": images(inner, lambda m, eid=eid: cp.blob(m["id"]))})
    posts.sort(key=lambda p: (p["at"], p["id"]))

    def targets(type_, link):
        return [{"target": object_text(t), "at": e.created or 0} for e in _mine(repo, type_)
                if isinstance(t := first_oid(e.record, link), bytes)]

    reacts = [{"target": object_text(t), "key": str(e.record.get("key") or HEART), "at": e.created or 0}
              for e in _mine(repo, REACT) if isinstance(t := first_oid(e.record, "react"), bytes)]
    muted = app.muted()
    follows = [{"identity": identity_text(i), "location": (locs or [""])[0], "muted": i in muted}
               for i, locs in app.following().items()]
    circles = []
    for c in repo.circles.list():
        if c["status"] != "in":
            continue
        r = repo.circles.roster(c["cid"])
        circles.append({"id": c["cid"].hex(), "name": r["name"], "kind": r["kind"],
                        "members": [identity_text(i) for i in r["members"]],
                        "admins": [identity_text(i) for i in r["admins"]]})
    messages = []
    dm = repo.dm
    from coulomb.dm import APP, MLS_REJOIN, RESEND, RESET, UNOPENED

    for x in reversed(dm.items.newest(1 << 30, APP)):
        if x["inner"]["type"] not in (RESET, RESEND, MLS_REJOIN, UNOPENED):
            messages.append({k: v for k, v in x.items() if k in ("id", "conv", "from", "at", "inner", "ref", "deleted")})
    return {
        "format": FORMAT, "made": repo.clock(), "by": f"coulomb {__version__}",
        "identity": identity_text(me), "locations": list(repo.authority.locations),
        "profile": {"name": prof.get("name") or "", "bio": prof.get("bio") or "",
                    **({"avatar": avatar} if avatar else {})},
        "posts": posts, "likes": targets(LIKE, "like"), "reposts": targets(REPOST, "repost"), "reacts": reacts,
        "drafts": [{"text": r.get("text", ""), **{k: object_text(r[k]) for k in ("reply_to", "quote")
                                                   if isinstance(r.get(k), bytes)}} for _, r in app.drafts()],
        "follows": follows, "public_follows": app.host.follows.public(),
        "labelers": [{"identity": identity_text(i), "location": (v["locations"] or [""])[0], "actions": v["actions"]}
                     for i, v in app.labelers().items()],
        "settings": app.settings(),
        "circles": circles,
        "messages": messages,
    }


# --- import --------------------------------------------------------------------------------


@contextmanager
def _at(repo, ms: int):
    """What's made inside is dated `ms` (when it was first made)."""
    clock = repo.clock
    repo.clock = lambda: ms
    try:
        yield
    finally:
        repo.clock = clock


class _Map:
    """Old ids to new: this account's, then what moved before it."""

    def __init__(self, known: dict | None):
        self.known = dict(known or {})
        self.mine: dict[bytes, bytes] = {}

    def get(self, old: bytes) -> bytes | None:
        return self.mine.get(old) or self.known.get(old)

    def text(self, s: str) -> str:
        """`s` with the old identity ids it names (@c1i…) as the new ones."""
        for old, new in list(self.mine.items()) + list(self.known.items()):
            if len(old) == len(new) and old != new:
                try:
                    s = s.replace(identity_text(old), identity_text(new))
                except ValueError:
                    pass
        return s


def _identity(s) -> bytes | None:
    try:
        return parse_identity(s) if isinstance(s, str) else None
    except ValueError:
        return None


def _object(s) -> bytes | None:
    try:
        return parse_object(s) if isinstance(s, str) else None
    except ValueError:
        return None


def import_(profile, content: dict, known: dict | None = None, locate=None) -> dict:
    """Make the archive's content again as this account. `known`: {old id:
    new id} (bytes) of others that moved already; `locate(new identity)`:
    where they are now, if not where the archive says. Returns {"posts", "likes",
    ..., "pending", "moved": {old: new}} (moved: this account's, to share)."""
    from microblog.app import HEART

    app, repo = profile.app, profile.repo
    m = _Map(known)
    old_me = _identity(content.get("identity"))
    if old_me is None:
        raise ArchiveError("a damaged archive (no identity)")
    if any(r.get("from") == old_me for _, r in repo.box.items(MOVED)):
        raise ArchiveError("this archive was imported here already")
    m.mine[old_me] = repo.iid
    report = {"posts": 0, "likes": 0, "reposts": 0, "reacts": 0, "drafts": 0, "follows": 0, "circles": 0,
              "messages": 0, "pending": 0, "skipped": []}
    pending: list[dict] = []

    p = content.get("profile") or {}
    app.set_profile(p.get("name") or None, p.get("bio") or None, p.get("avatar") or None)

    for f in content.get("follows") or []:
        old = _identity(f.get("identity"))
        if old is None:
            continue
        new = m.get(old)
        if new is None:
            pending.append({"kind": "follow", "old": old, "location": str(f.get("location") or ""),
                            "muted": bool(f.get("muted"))})
            continue
        _follow(app, new, (locate and locate(new)) or f.get("location"), bool(f.get("muted")), report)
    if content.get("public_follows"):
        app.set_public_follows(True)
    for lb in content.get("labelers") or []:
        who = m.get(_identity(lb.get("identity")) or b"")
        if who is not None:
            app.set_labeler(who, lb.get("location") or None, lb.get("actions") or None, True)
    s = content.get("settings") or {}
    if s.get("labeling"):
        app.set_labeling(True)
    syn = s.get("syndication") or {}
    if any(syn.values()):
        app.set_syndication(syn.get("websub"), syn.get("webmention"), bool(syn.get("bridgy")), bool(syn.get("mentions")))

    circles = {}
    for c in content.get("circles") or []:
        try:
            cid = repo.circles.create(str(c.get("name") or ""), str(c.get("kind") or "posts"))
        except Exception as e:  # noqa: BLE001 -- one circle that can't be made doesn't stop the rest
            report["skipped"].append(f"circle {c.get('name')!r}: {e}")
            continue
        circles[str(c.get("id"))] = cid
        report["circles"] += 1
        others = [m.get(i) for i in map(_identity, c.get("members") or []) if i is not None and i != old_me]
        for who in [w for w in others if w is not None]:
            try:
                repo.circles.add(cid, [who])
            except Exception as e:  # noqa: BLE001
                report["skipped"].append(f"adding someone to {c.get('name')!r}: {e}")
        waiting = [i for i in map(_identity, c.get("members") or []) if i is not None and i != old_me and m.get(i) is None]
        pending += [{"kind": "member", "old": i, "circle": cid} for i in waiting]

    for post in content.get("posts") or []:
        old = _object(post.get("id"))
        if old is None:
            continue
        refs = {k: _object(post.get(k)) for k in ("reply_to", "quote")}
        new_refs = {k: (m.get(v) if v is not None else None) for k, v in refs.items()}
        circle = circles.get(post["circle"]) if post.get("circle") else None
        if post.get("circle") and circle is None:
            report["skipped"].append("a post in a circle that couldn't be made")
            continue
        imgs = [(i["data"], "", i.get("alt") or "") for i in post.get("images") or [] if isinstance(i.get("data"), bytes)]
        try:
            with _at(repo, int(post.get("at") or repo.clock())):
                new = app.post(m.text(str(post.get("text") or "")), new_refs["reply_to"], new_refs["quote"], imgs,
                               circle=circle)
        except Exception as e:  # noqa: BLE001
            report["skipped"].append(f"a post: {e}")
            continue
        m.mine[old] = new
        report["posts"] += 1
        for k, v in refs.items():
            if v is not None and new_refs[k] is None:
                pending.append({"kind": k, "post": new, "old": v})

    def target(kind, x):
        t = _object(x.get("target"))
        if t is None:
            return None
        new = m.get(t)
        if new is None:
            pending.append({"kind": kind, "old": t, "at": int(x.get("at") or 0), "key": str(x.get("key") or "")})
        return new

    for x in content.get("likes") or []:
        if (t := target("like", x)) is not None:
            with _at(repo, int(x.get("at") or repo.clock())):
                app.like(t)
            report["likes"] += 1
    for x in content.get("reposts") or []:
        if (t := target("repost", x)) is not None:
            with _at(repo, int(x.get("at") or repo.clock())):
                app.repost(t)
            report["reposts"] += 1
    for x in content.get("reacts") or []:
        if (t := target("react", x)) is not None:
            with _at(repo, int(x.get("at") or repo.clock())):
                app.react(t, str(x.get("key") or HEART))
            report["reacts"] += 1

    for d in content.get("drafts") or []:
        refs = {k: m.get(o) if (o := _object(d.get(k))) is not None else None for k in ("reply_to", "quote")}
        app.save_draft(m.text(str(d.get("text") or "")), refs["reply_to"], refs["quote"])
        report["drafts"] += 1

    report["messages"] = _messages(repo.dm, content.get("messages") or [], m)

    report["pending"] = len(pending)
    repo.box.put({"type": MOVED, "from": old_me, "made": int(content.get("made") or 0),
                  "ids": [[k, v] for k, v in m.mine.items()], "pending": pending})
    report["moved"] = dict(m.mine)
    return report


def _follow(app, iid: bytes, location, muted: bool, report: dict):
    if iid == app.me or not location:
        return
    try:
        app.follow(iid, str(location))
    except Exception as e:  # noqa: BLE001
        report["skipped"].append(f"following {identity_text(iid)[:16]}…: {e}")
        return
    report["follows"] += 1
    if muted:
        app.mute(iid, True)


def _messages(dm, items: list, m: _Map) -> int:
    """The message history, under the conversations' new ids (a group
    keeps its id: its members move it together, or start a new one)."""
    n = 0
    for x in items:
        if not (isinstance(x, dict) and isinstance(x.get("id"), bytes) and isinstance(x.get("inner"), dict)
                and isinstance(x["inner"].get("type"), str)):
            continue
        conv, sender = x.get("conv"), x.get("from")
        if isinstance(conv, bytes):
            conv = m.get(conv) or conv
        if isinstance(sender, bytes):
            sender = m.get(sender) or sender
        eid = hashlib.sha256(b"coulomb-archive/message" + x["id"]).digest()
        extra = {k: x[k] for k in ("ref", "deleted") if k in x}
        if dm._remember(eid, conv, sender, b"", int(x.get("at") or 0), x["inner"], via="archive", **extra):
            n += 1
    dm.save()
    return n


def _pointed(repo, rec: dict, kind: str, new: bytes) -> dict:
    """A post's record replying to (or quoting) `new` instead: its other
    links (tags, mentions) as they were."""
    from microblog.schema import _links, first_oid

    drop = {"reply", "root"} if kind == "reply_to" else {"quote"}
    links = [x for x in rec.get("links") or [] if x[0] not in drop]
    if kind == "reply_to":
        parent = repo.store.entity(new)
        root = first_oid(parent.record, "root") if parent is not None and parent.record else None
        links += [["reply", new], ["root", root or new]]
    else:
        links.append(["quote", new])
    return {**rec, "links": _links(links)}


def moved(repo) -> dict[bytes, bytes]:
    """{old id: new id} of what this account imported."""
    out = {}
    for _, r in repo.box.items(MOVED):
        out.update({x[0]: x[1] for x in r.get("ids") or [] if isinstance(x, list) and len(x) == 2
                    and isinstance(x[0], bytes) and isinstance(x[1], bytes)})
    return out


def relink(profile, known: dict, locate=None) -> int:
    """What an import left waiting on others (replies and quotes of their
    posts, likes, follows, circle members), now that `known` maps their old
    ids to new ones. Returns how many were done."""
    app, repo = profile.app, profile.repo
    done = 0
    for eid, r in repo.box.items(MOVED):
        left = []
        for p in r.get("pending") or []:
            new = known.get(p.get("old"))
            if new is None:
                left.append(p)
                continue
            kind = p.get("kind")
            try:
                if kind == "follow":
                    _follow(app, new, (locate and locate(new)) or p.get("location"), bool(p.get("muted")),
                            {"follows": 0, "skipped": []})
                elif kind == "member":
                    repo.circles.add(p["circle"], [new])
                elif kind in ("like", "repost", "react"):
                    with _at(repo, int(p.get("at") or repo.clock())):
                        if kind == "like":
                            app.like(new)
                        elif kind == "repost":
                            app.repost(new)
                        else:
                            app.react(new, p.get("key") or "❤️")
                elif kind in ("reply_to", "quote"):
                    e = repo.store.entity(p["post"])
                    if e is None or not e.live or e.record is None:
                        continue
                    repo.edit(p["post"], _pointed(repo, e.record, kind, new))
            except Exception:  # noqa: BLE001 -- try again at the next relink
                left.append(p)
                continue
            done += 1
        if len(left) != len(r.get("pending") or []):
            repo.box.edit(eid, {**r, "pending": left})
    return done


class Movers:
    """Who moved to a place already (a server's accounts, a folder of
    devices): {old id: new id} in one file, `path`, that every import adds
    to, so the next import and `relink` find them. `locate(new identity)`:
    where someone is now (None: where their archive said)."""

    def __init__(self, path, locate=None):
        import threading
        from pathlib import Path

        self.path, self._locate, self._lock = Path(path), locate, threading.Lock()

    def known(self) -> dict[bytes, bytes]:
        try:
            pairs = decode(self.path.read_bytes())
        except (OSError, ValueError):
            return {}
        return {x[0]: x[1] for x in pairs if isinstance(x, list) and len(x) == 2
                and isinstance(x[0], bytes) and isinstance(x[1], bytes)} if isinstance(pairs, list) else {}

    def add(self, moved: dict[bytes, bytes]):
        from coulomb.vault import write_atomic

        with self._lock:
            got = {**self.known(), **moved}
            write_atomic(self.path, encode([[k, v] for k, v in got.items()]), 0o600)

    def locate(self, iid: bytes) -> str | None:
        return self._locate(iid) if self._locate else None
