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
                "link"?: {"as": "quote" | "reply" | "like" | "repost", "url", "card"?},
                "images": [{"data", "alt"}]}],          oldest first
     "likes": [{"target", "at"}], "reposts": [...], "reacts": [{"target", "key", "at", "circle"?: id}],
     "drafts": [{"text", "reply_to"?, "quote"?, "link"?, "link_as"?, "circle"?: id}],
     "follows": [{"identity", "location", "muted"}], "public_follows": bool,
     "labelers": [{"identity", "location", "actions"}], "settings": {"labeling", "syndication"},
     "circles": [{"id", "name", "kind", "members": [identity], "admins": [identity]}],
     "messages": [history item: {"id", "conv", "from", "at", "inner", ...}]}

An archive can also be made without opening anything (`keyless`: an
account moving to another server, or a server's operator, for every
account at once): it holds the account's folder as it is, sealed things
sealed, under "account": {"kind": ACCOUNT, "data_format", "name",
"files": {path: bytes}} and nothing else, in a file not sealed again
("plain" instead of "kdf"/"sealed": what it holds is as sealed as on the
server). What its site has published and the server doesn't keep a copy of
(`Store.leave_at_home`) can stay there: "homes": {repository folder: its
site's address}, the files read from there by the new server (web_move),
which "id" (16 bytes) names. A server whose version keeps folders the same way
(ACCOUNT_FORMAT) adopts the folder: the same identity, signing in with
the same password. Otherwise the folder is opened with the old password
(`open_dir`: by this version, or by `opener`, a command of a version that
can: `coulomb-app open-account DIR`, key on stdin, content out) into the
content above, and imported as usual. So is a folder on the server
itself that an older version left (at sign-in: coulomb_app.web_move).

Importing makes everything again as the new account, at the times it was
first made, and maps old ids to new: the account's own (`moved`, kept in
its box) and, given `known`, other accounts' that moved already (a
server's map: `coulomb_app.hosted`). What points at something that hasn't
moved yet waits (`pending`), and `relink` fixes it when it has.

An account file over PART_MAX travels in parts, as do the files its site
holds (for a new server that can't read them from there), each part a file
of its own: {"format": PART_FORMAT, "archive": the account file's "id",
"kind": "account" | "home" | "export", "part": k (from 1), "of": n, "entries":
[[repo, path, at, size, bytes]]}. An "account" part is a piece of the account
file (repo and path ""), an "export" one of an export (`seal`'s file, named by
an id of its own); a "home" one holds files of a repository's site, or pieces
of one (`at` into `size`). Home parts can come in any order, or not
at all: each file is checked as it arrives (web_move).
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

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
ACCOUNT = "coulomb-web-account@1"  # a keyless archive's folder
ACCOUNT_FORMAT = "coulomb-account@1"  # how this version keeps a web account's folder (FORMAT_FILE in it)
FORMAT_FILE = "data_format"
MOVED_AWAY = "moved_away"  # (in a folder whose account moved to another server)
MOVING_IN = "moving_in.json"  # (in one that moved here, while its site's files are copied: web_move)
OUT = "_out"  # (in one that moved away: its file, and its parts, as they were made)
EXPORTS = "_export"  # (an export in parts, while its parts are downloaded: coulomb_app.hosted)
IMPORTS = "_import"  # (parts of exports being imported, until each is whole)
PARTS_IN = "_parts_in"  # (in one moving in: pieces of files from its parts, until they're whole)
PART_FORMAT = "coulomb-archive-part@1"
PART_MAX = 24 * 1024 * 1024  # (an upload, with the form: under the server's MAX_UPLOAD)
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
        if "plain" in outer:
            content = decode(outer["plain"], ARCHIVE_MAX)
        else:
            content = decode(Vault(_key(passphrase, outer["kdf"])).unseal(outer["sealed"], AAD), ARCHIVE_MAX)
    except VaultError:
        raise ArchiveError("wrong passphrase") from None
    except (KeyError, TypeError, ValueError):
        raise ArchiveError("a damaged archive") from None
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
    """The account's archive content (Profile: its app and repo, opened).
    What this device can't open (its box, when its keys are elsewhere) is
    left out and named in "missing"."""
    from coulomb.circle import APP as CIRCLE
    from coulomb.dm import APP, MLS_REJOIN, RESEND, RESET, UNOPENED
    from microblog.app import HEART
    from microblog.schema import LIKE, POST, REACT, REPOST, first_oid, web_of

    app, repo = profile.app, profile.repo
    me = repo.iid
    missing: list[str] = []

    def part(what: str, fn, default):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 -- what can't be opened here is named, the rest goes
            missing.append(f"{what}: {e}")
            return default

    prof = app.profile_of(me)
    avatar = part("the profile picture", lambda: app.blob(parse_object(prof["avatar"])) if prof.get("avatar")
                  else None, None)

    def images(inner, get):
        return [{"data": data, "alt": m.get("alt") or ""} for m in inner.get("embeds") or []
                if isinstance(m.get("id"), bytes) and (data := get(m)) is not None]

    def link(r) -> dict:  # (the page a link post is about, and its card: C.LK)
        w = web_of(r)
        return {"link": {"as": w["rel"], "url": w["url"], **({"card": w["card"]} if w.get("card") else {})}} \
            if w else {}

    posts = []
    for e in _mine(repo, POST):
        r = e.record
        posts.append({"id": object_text(e.id), "at": e.created or 0, "text": r.get("text") or "",
                      "reply_to": _oid(first_oid(r, "reply")), "quote": _oid(first_oid(r, "quote")), **link(r),
                      "images": images(r, lambda m: app.blob(m["id"]))})

    def circle_posts():
        cp, out = app.circle_posts, []
        idx = cp.index()
        for x in repo.items.newest(1 << 30, CIRCLE):
            rec = idx["posts"].get(x["id"])
            if rec is None or rec["author"] != me:
                continue
            inner = rec["inner"]
            out.append({"id": object_text(x["id"]), "at": rec["created"] or 0, "text": inner.get("text") or "",
                        "reply_to": _oid(first_oid(inner, "reply")), "quote": _oid(first_oid(inner, "quote")),
                        **link(inner), "circle": rec["cid"].hex(), "images": images(inner, lambda m: cp.blob(m["id"]))})
        return out

    posts += part("posts in circles", circle_posts, [])
    posts.sort(key=lambda p: (p["at"], p["id"]))

    def targets(type_, link):
        return [{"target": object_text(t), "at": e.created or 0} for e in _mine(repo, type_)
                if isinstance(t := first_oid(e.record, link), bytes)]

    reacts = [{"target": object_text(t), "key": str(e.record.get("key") or HEART), "at": e.created or 0}
              for e in _mine(repo, REACT) if isinstance(t := first_oid(e.record, "react"), bytes)]

    def circle_reacts():  # (and in my circles, as the posts in them are)
        names = {c["cid"] for c in repo.circles.list() if c["status"] == "in"}
        out = []
        for x in repo.items.newest(1 << 30, CIRCLE):
            inner = x.get("inner") if isinstance(x.get("inner"), dict) else {}
            if x.get("from") == me and x.get("circle") in names and inner.get("type") == REACT and \
                    isinstance(t := first_oid(inner, "react"), bytes):
                out.append({"target": object_text(t), "key": str(inner.get("key") or HEART), "at": x.get("at") or 0,
                            "circle": x["circle"].hex()})
        return out

    reacts += part("reactions in circles", circle_reacts, [])
    muted = part("mutes", app.muted, set())
    follows = [{"identity": identity_text(i), "location": (locs or [""])[0], "muted": i in muted}
               for i, locs in part("follows", app.following, {}).items()]

    def circles():
        out = []
        for c in repo.circles.list():
            if c["status"] != "in":
                continue
            r = repo.circles.roster(c["cid"])
            out.append({"id": c["cid"].hex(), "name": r["name"], "kind": r["kind"],
                        "members": [identity_text(i) for i in r["members"]],
                        "admins": [identity_text(i) for i in r["admins"]]})
        return out

    def messages():
        return [{k: v for k, v in x.items() if k in ("id", "conv", "from", "at", "inner", "ref", "deleted")}
                for x in reversed(repo.dm.items.newest(1 << 30, APP))
                if x["inner"]["type"] not in (RESET, RESEND, MLS_REJOIN, UNOPENED)]

    return {
        "format": FORMAT, "made": repo.clock(), "by": f"coulomb {__version__}",
        "identity": identity_text(me), "locations": list(repo.authority.locations),
        "profile": {"name": prof.get("name") or "", "bio": prof.get("bio") or "",
                    **({"avatar": avatar} if avatar else {})},
        "posts": posts, "likes": targets(LIKE, "like"), "reposts": targets(REPOST, "repost"), "reacts": reacts,
        "drafts": part("drafts", lambda: [{"text": r.get("text", ""), **{k: object_text(r[k]) for k in
                                                                         ("reply_to", "quote")
                                                                         if isinstance(r.get(k), bytes)},
                                           **({"link": r["link"], "link_as": r.get("link_as", "quote")}
                                              if isinstance(r.get("link"), str) else {}),
                                           **({"circle": r["circle"].hex()} if isinstance(r.get("circle"), bytes)
                                              else {})}
                                          for _, r in app.drafts()], []),
        "follows": follows, "public_follows": part("follow settings", app.host.follows.public, False),
        "labelers": part("labelers", lambda: [{"identity": identity_text(i), "location": (v["locations"] or [""])[0],
                                               "actions": v["actions"]} for i, v in app.labelers().items()], []),
        "settings": part("settings", app.settings, {}),
        "circles": part("circles", circles, []),
        "messages": part("messages", messages, []),
        "missing": missing,
    }


# --- without opening anything: the account's folder as it is -------------------------------


def _folder_paths(folder: Path, tmp: Path, home=None, homes=None, left=None) -> dict[str, _File]:
    """Every file of an account's folder, consistent, as files to copy: SQLite
    databases through their backup API, into `tmp`; the rest as they are. A
    repository's files left at its home (`Store.leave_at_home`) come from there,
    `home(iid, path)`, so the archive is whole: what's moved has them all --
    unless its identity is in `homes` ({iid: its site's address}): then they stay
    there, and `left` gets {repository folder: that address}."""
    import sqlite3

    from coulomb.backup import SKIP_SUFFIXES, _is_sqlite

    out = {}
    for i, f in enumerate(sorted(folder.rglob("*"))):
        if not f.is_file() or f.name.endswith(SKIP_SUFFIXES):
            continue
        rel = f.relative_to(folder).as_posix()
        if _is_sqlite(f):
            a, b = sqlite3.connect(f), sqlite3.connect(tmp / f"{i}.db")
            try:
                a.backup(b)
            finally:
                b.close()
                a.close()
            if f.name == "index.sqlite" and (f.parent / "files").is_dir():
                repo = f.parent.relative_to(folder).as_posix()
                url = (homes or {}).get(_owner(tmp / f"{i}.db"))
                if url is not None and left is not None:
                    left[repo] = url
                else:
                    out.update(_from_home(tmp / f"{i}.db", repo, tmp / f"{i}.home", home))
            f = tmp / f"{i}.db"
        out[rel] = _File(f)
    return out


def fill_from_home(folder: Path, home):
    """Put every repository's files left at its home back in an account's folder (a copy:
    for something that reads the folder alone, such as an older version's opener)."""
    for index in sorted(Path(folder).rglob("index.sqlite")):
        files = index.parent / "files"
        if not files.is_dir():
            continue
        with tempfile.TemporaryDirectory() as tmp:
            for rel, f in _from_home(index, "", Path(tmp) / "home", home).items():
                dest = files / rel.removeprefix("/files/")
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(f.path, dest)


def _owner(index: Path) -> bytes | None:
    """A repository's identity, from its index."""
    import sqlite3

    db = sqlite3.connect(index)
    try:
        row = db.execute("SELECT v FROM meta WHERE k='owner'").fetchone()
        return decode(row[0]) if row else None
    except sqlite3.OperationalError:
        return None
    finally:
        db.close()


def at_home(index: Path, after: str = "", limit: int = -1) -> list[str]:
    """The paths a repository left at its home (`Store.leave_at_home`) after `after`, in
    order: read only."""
    import sqlite3

    db = sqlite3.connect(f"file:{index}?mode=ro", uri=True)
    try:
        return [r[0] for r in db.execute("SELECT path FROM at_home WHERE path>? ORDER BY path LIMIT ?",
                                         (after, limit))]
    except sqlite3.OperationalError:  # (from before)
        return []
    finally:
        db.close()


def repositories(folder: Path) -> dict[str, bytes]:
    """{repository folder (relative): its identity} of an account's folder."""
    folder = Path(folder)
    out = {}
    for index in sorted(folder.rglob("index.sqlite")):
        if (index.parent / "files").is_dir():
            iid = _owner(index)
            if iid is not None:
                out[index.parent.relative_to(folder).as_posix()] = iid
    return out


def _from_home(index: Path, repo: str, tmp: Path, home) -> dict[str, _File]:
    """A repository's files left at its home, fetched into `tmp` (and no longer marked so
    in the copy of its index, `index`): {archive path: file}."""
    import sqlite3

    from coulomb.codec import decode

    db = sqlite3.connect(index)
    try:
        try:
            paths = [r[0] for r in db.execute("SELECT path FROM at_home")]
        except sqlite3.OperationalError:  # (from before)
            return {}
        if not paths:
            return {}
        if home is None:
            raise ArchiveError("this account's published files are at its home, which can't be read from here")
        owner = db.execute("SELECT v FROM meta WHERE k='owner'").fetchone()
        iid = decode(owner[0]) if owner else None
        out, got = {}, []
        tmp.mkdir()
        for n, path in enumerate(paths):
            data = home(iid, path)
            if data is None:
                continue  # (erased since, or never there: it's read as missing, as it would have been)
            (tmp / str(n)).write_bytes(data)
            out[f"{repo}/files/{path}"] = _File(tmp / str(n))
            got.append((path,))
        db.executemany("DELETE FROM at_home WHERE path=?", got)
        db.commit()
        return out
    finally:
        db.close()


def keyless(folder, name: str, home=None, homes=None, aid: bytes | None = None):
    """An archive of the web account in `folder` (a server's), made without
    opening anything: for the server it moves to, to adopt as it is (the
    same account format) or open with the old password. Bytes-like: it's
    written to a temporary file, a file at a time, and mapped (the same
    bytes as `encode` makes, without holding the account in memory). `home(iid,
    path)`: its files left at its home; `homes` ({iid: site address}): whose
    stay there (see `_folder_paths`), the file named by `aid`."""
    import mmap
    import tempfile

    folder = Path(folder)
    if not (folder / "master.web").exists():
        raise ArchiveError(f"{folder} isn't a web account (no master.web)")
    with tempfile.TemporaryDirectory() as tmp:
        left: dict[str, str] = {}
        files = {k: v for k, v in _folder_paths(folder, Path(tmp), home, homes, left).items()
                 if k not in (FORMAT_FILE, MOVED_AWAY, MOVING_IN, "notify.json")  # (web_notify)
                 and not k.startswith((OUT + "/", PARTS_IN + "/", EXPORTS + "/", IMPORTS + "/"))}
        account = {"kind": ACCOUNT, "data_format": account_format(folder), "name": name, "files": files}
        if left:
            account.update({"homes": left, "id": aid or os.urandom(16)})
        content = {"format": FORMAT, "made": int(time.time() * 1000), "by": f"coulomb {__version__}",
                   "account": account}
        with tempfile.TemporaryFile() as out:  # (the map keeps it, until the map's gone)
            _write_encoded({"format": FORMAT, "plain": _Encoded(content)}, out.write)
            out.flush()
            return mmap.mmap(out.fileno(), 0, access=mmap.ACCESS_READ)


# --- parts --------------------------------------------------------------------------------


def account_parts(data) -> int:
    """How many parts an account file of `data` travels in."""
    return max(1, -(-len(data) // PART_MAX))


def account_part(data, aid: bytes, k: int, kind: str = "account") -> bytes:
    """Part k (from 1) of the account file (or the export: `kind`) `data` (bytes-like), named
    by `aid`."""
    n = account_parts(data)
    if not 1 <= k <= n:
        raise ArchiveError("no such part")
    at = (k - 1) * PART_MAX
    return encode({"format": PART_FORMAT, "archive": aid, "kind": kind, "part": k, "of": n,
                   "entries": [["", "", at, len(data), bytes(data[at:at + PART_MAX])]]})


def home_parts(folder: Path, home, aid: bytes, out: Path) -> int:
    """The files an account's repositories left at home, read with `home(iid, path)`, written to
    the folder `out` (new) in parts (1, 2, ...: under PART_MAX each, a file in pieces if it's
    bigger), all or none. Returns how many. What its home doesn't have any more isn't in them."""
    folder, final = Path(folder), Path(out)
    out = final.with_name(final.name + ".new")
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    made: list[Path] = []
    cur: list = []
    size = 0

    def flush():
        nonlocal cur, size
        if cur:
            made.append(out / f"{len(made) + 1}.tmp")
            made[-1].write_bytes(encode(cur))
        cur, size = [], 0

    for repo, iid in repositories(folder).items():
        for path in at_home(folder / repo / "index.sqlite"):
            data = home(iid, path)
            if data is None:
                continue
            at = 0
            while True:
                if size >= PART_MAX:
                    flush()
                chunk = data[at:at + PART_MAX - size]
                cur.append([repo, path, at, len(data), chunk])
                size += len(chunk)
                at += len(chunk)
                if at >= len(data):
                    break
    flush()
    for k, f in enumerate(made, 1):
        part = {"format": PART_FORMAT, "archive": aid, "kind": "home", "part": k, "of": len(made),
                "entries": decode(f.read_bytes(), ARCHIVE_MAX)}
        (out / str(k)).write_bytes(encode(part))
        f.unlink()
    out.rename(final)
    return len(made)


def read_part(data) -> dict:
    """A part (PART_FORMAT), checked to be one; ArchiveError if it isn't."""
    try:
        part = decode(bytes(data), ARCHIVE_MAX)
    except ValueError:
        part = None
    if not isinstance(part, dict) or part.get("format") != PART_FORMAT:
        raise ArchiveError("not a part of a coulomb account")
    k, n, entries = part.get("part"), part.get("of"), part.get("entries")
    if not (isinstance(part.get("archive"), bytes) and part.get("kind") in ("account", "home", "export")
            and isinstance(k, int) and isinstance(n, int) and 1 <= k <= n and isinstance(entries, list)
            and all(isinstance(e, list) and len(e) == 5 and isinstance(e[0], str) and isinstance(e[1], str)
                    and isinstance(e[2], int) and isinstance(e[3], int) and isinstance(e[4], bytes)
                    and 0 <= e[2] and e[2] + len(e[4]) <= e[3] for e in entries)):
        raise ArchiveError("a damaged part")
    return part


def checks_out(path: str, data: bytes, owner: bytes) -> bool:
    """Whether a site file of `owner`'s that came from elsewhere is what its path says: objects
    and packs are named by their content's hash. (Pages can't be told: they're taken.)"""
    from coulomb import layout
    from coulomb.crypto import tagged_hash
    from coulomb.ids import object_id, unb32

    if not path.startswith(layout.ROOT):
        return True
    rel = path[len(layout.ROOT):]
    try:
        if rel.startswith("o/"):
            oid = owner + unb32(rel.rsplit("/", 1)[1])
            return any(object_id(owner, kind, data) == oid for kind in ("blob", "record"))  # (sealed: blobs)
        if rel.startswith("p/") and rel.endswith(".cbor") and "/" not in rel[2:]:
            d = unb32(rel[2:-len(".cbor")])
            return bool(d) and tagged_hash("pack", data, d[0]) == d
    except ValueError:
        return False
    return False  # (nothing else is left at home: see `Store.may_leave`)


class _File:
    """Bytes in a file, encoded as a byte string by `_write_encoded` (copied a piece at a time)."""

    def __init__(self, path: Path):
        self.path, self.size = path, path.stat().st_size


class _Encoded:
    """A value encoded, as a byte string (`encode(value)`, written without being held whole)."""

    def __init__(self, value):
        self.value = value
        n = [0]
        _write_encoded(value, lambda b: n.__setitem__(0, n[0] + len(b)), sizes_only=True)
        self.size = n[0]


def _write_encoded(v, write, sizes_only: bool = False):
    """`write(encode(v))` a piece at a time, `v` holding _File and _Encoded values."""
    from coulomb.codec import _head

    if isinstance(v, _File):
        write(_head(2, v.size))
        if sizes_only:
            write(_Zeros(v.size))
            return
        with open(v.path, "rb") as f:
            left = v.size
            while left > 0:
                chunk = f.read(min(left, 1 << 20))
                if not chunk:
                    raise ArchiveError(f"{v.path.name} changed while it was copied")
                write(chunk)
                left -= len(chunk)
    elif isinstance(v, _Encoded):
        write(_head(2, v.size))
        _write_encoded(v.value, write, sizes_only)
    elif isinstance(v, dict):
        items = sorted((encode(k), val) for k, val in v.items())
        write(_head(5, len(items)))
        for kb, val in items:
            write(kb)
            _write_encoded(val, write, sizes_only)
    elif isinstance(v, (list, tuple)):
        write(_head(4, len(v)))
        for x in v:
            _write_encoded(x, write, sizes_only)
    else:
        write(encode(v))


class _Zeros:
    """(A length only: what `_Encoded` counts a file as.)"""

    def __init__(self, n: int):
        self.n = n

    def __len__(self):
        return self.n


def account_format(folder: Path) -> str:
    """A web account folder's format (one from before it was written down: the first)."""
    f = Path(folder) / FORMAT_FILE
    return f.read_text().strip() if f.exists() else ACCOUNT_FORMAT


def account_kdf(content: dict) -> dict:
    """How the old account's password makes its key (kdf.js, `secrets.web_keys`)."""
    import json

    try:
        return json.loads(content["account"]["files"]["master.web"])["kdf"]
    except (KeyError, TypeError, ValueError):
        raise ArchiveError("a damaged archive (no key wrapping)") from None


def unpack(content: dict, base: Path) -> str:
    """A keyless archive's account folder, written to `base` (new). Returns its format."""
    acct = content.get("account") or {}
    if acct.get("kind") != ACCOUNT or not isinstance(acct.get("files"), dict):
        raise ArchiveError("not an account archive")
    base.mkdir(parents=True, mode=0o700)
    root = base.resolve()
    for rel, data in acct["files"].items():
        p = (base / rel).resolve()
        if not isinstance(rel, str) or not isinstance(data, bytes) or root not in p.parents:
            raise ArchiveError("a damaged archive (a file outside the account)")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return str(acct.get("data_format"))


def open_account(content: dict, server_key: bytes, opener: list[str] | None = None) -> dict:
    """The full archive content of a keyless archive's account, opened with
    its server key (from the old password)."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp) / "account"
        return open_dir(base, unpack(content, base), server_key, opener, content.get("by"))


def open_dir(base: Path, data_format: str, server_key: bytes, opener: list[str] | None = None,
             by: str | None = None) -> dict:
    """An account folder (a copy: opening writes to it) as archive content:
    here, if this version reads its format, else by `opener` (a command of
    a version that does)."""
    if data_format == ACCOUNT_FORMAT:
        return open_folder(base, server_key)
    if not opener:
        raise ArchiveError(f"this account is {data_format}: it needs the version of coulomb that made it"
                           + (f" ({by})" if by else "") + " to open (the server's archive opener)")
    import subprocess

    got = subprocess.run([*opener, "open-account", str(base)], input=server_key.hex().encode(),
                         capture_output=True, timeout=3600, check=False)
    if got.returncode != 0:
        raise ArchiveError(f"the archive opener failed: {got.stderr.decode(errors='replace').strip()[-500:]}")
    return decode(got.stdout, ARCHIVE_MAX)


def open_folder(base: Path, server_key: bytes) -> dict:
    """(This version's.) A web account's folder, opened with its server key, as archive content."""
    from coulomb.transport import DirFetcher

    from .controller import Client
    from .secrets import SecretsError, WebMaster

    try:
        master = WebMaster.load(base, server_key)
    except SecretsError:
        raise ArchiveError("that isn't the password the old account had") from None
    client = Client(base, DirFetcher({}), master=None)
    client.unlock_key(master)
    ids = client.ids()
    if not ids:
        raise ArchiveError("no identity in this account")
    with contextlib.suppress(Exception):  # (if it can't: what's private is named in "missing")
        client.unlock_private()
    return export(client.profile(ids[0]))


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
              "messages": 0, "pending": 0, "skipped": [], "missing": list(content.get("missing") or [])}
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
        app.set_syndication(syn.get("websub"), syn.get("webmention"), mentions=bool(syn.get("mentions")))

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
                lk = post.get("link") if isinstance(post.get("link"), dict) else {}
                web = (str(lk.get("as")), str(lk.get("url"))) if lk.get("as") and lk.get("url") else None
                new = app.post(m.text(str(post.get("text") or "")), new_refs["reply_to"], new_refs["quote"], imgs,
                               circle=circle, web=web, card=lk.get("card") if web else None)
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
        circle = circles.get(d["circle"]) if d.get("circle") else None
        if d.get("circle") and circle is None:  # (never out in public: its circle wasn't made)
            report["skipped"].append("a draft for a circle that couldn't be made")
            continue
        try:
            app.save_draft(m.text(str(d.get("text") or "")), refs["reply_to"], refs["quote"],
                           link=d.get("link") if isinstance(d.get("link"), str) else None,
                           link_as=str(d.get("link_as") or "quote"), circle=circle)
        except ValueError as e:
            report["skipped"].append(f"a draft: {e}")
            continue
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
        from coulomb.durable import locked
        from coulomb.vault import write_atomic

        with self._lock, locked(self.path):  # (and other workers: coulomb.placement)
            got = {**self.known(), **moved}
            write_atomic(self.path, encode([[k, v] for k, v in got.items()]), 0o600)

    def locate(self, iid: bytes) -> str | None:
        return self._locate(iid) if self._locate else None
