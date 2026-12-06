"""MLS groups (design C.B.9): TreeKEM and the MLS key schedule, following
the structure of RFC 9420. It is not wire-compatible with MLS.

Pure functions over a group state: a dict that encodes as CBOR, so a device
can seal it at rest. A commit or decrypt works on a copy and returns the new
state, so a forged or garbled message never changes the group.

Choices:
  * ciphersuite: X-Wing HPKE (`coulomb.hpke`), HKDF-SHA256,
    ChaCha20-Poly1305, Ed25519 (each leaf's device key)
  * the tree: array-based, left-balanced, always full (RFC 9420 App. C);
    leaf i is node 2i; parent nodes carry "unmerged" leaves
  * commits always carry an UpdatePath, and carry their adds and removes by
    value. The one standalone proposal is leaving: a member proposes
    removing its identity's own leaves, and the next commit (by anyone)
    includes them. The committer's direct path isn't filtered.
  * DeriveSecret(s, label) = HKDF(s, "coulomb-mls/v1 " + label [+ context])
  * the key schedule: joiner = DeriveSecret(Extract(init, commit secret),
    "joiner", context); the epoch secret and from it "sender data",
    "encryption", "exporter", "confirm", "authentication", "init" and
    "handshake" (the key commits are encrypted under, so the sequencer
    sees only ciphertext)
  * the confirmed transcript hash chains each signed commit; the
    confirmation tag is HMAC(confirm key, transcript)
  * application messages: each leaf's chain starts at
    DeriveSecret(encryption, "app" || leaf) (the encryption secret is then
    deleted); a message is signed by the sender's leaf key inside the AEAD,
    with sender data (leaf, generation) encrypted under the epoch's sender
    data key
  * a member device's leaf key starts as its key package (`kp` in its
    devkeys): one X-Wing key used for the Welcome and the first leaf key,
    replaced by its first commit
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import os

from . import chacha, hpke
from .codec import decode, encode
from .crypto import CryptoError, SigningKey, verify, verify_struct

KEEP_EPOCHS = 3  # epochs whose application messages still open, once read through (`prune_epochs`)
MAX_EPOCHS = 64  # held at most, however far behind a member is (catching up reads each one first)
MAX_SKIP = 1000  # per sender and epoch
MAX_SKIPPED = 2000
MAX_LEAVES = 64


class MLSError(ValueError):
    pass


# --- KDFs ---------------------------------------------------------------------------------


def _x(secret: bytes, label: bytes, ctx: bytes = b"", n: int = 32) -> bytes:
    return hpke.hkdf(secret, b"coulomb-mls/v1 " + label + ctx, n)


def _h(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _u32(i: int) -> bytes:
    return i.to_bytes(4, "big")


def kp_id(pub: bytes) -> bytes:
    """How a Welcome names the key package it's sealed to."""
    return _h(pub)[:16]


# --- tree math (RFC 9420 Appendix C) -------------------------------------------------------


def _level(x: int) -> int:
    k = 0
    while (x >> k) & 1:
        k += 1
    return k


def _left(x: int) -> int:
    return x ^ (1 << (_level(x) - 1))


def _right(x: int) -> int:
    return x ^ (3 << (_level(x) - 1))


def _parent(x: int) -> int:
    k = _level(x)
    return (x | (1 << k)) ^ (((x >> (k + 1)) & 1) << (k + 1))


def _sibling(x: int) -> int:
    p = _parent(x)
    return _right(p) if x < p else _left(p)


def _leaves(nodes: list) -> int:
    return (len(nodes) + 1) // 2


def _dirpath(x: int, n: int) -> list[int]:
    root, out = n - 1, []
    while x != root:
        x = _parent(x)
        out.append(x)
    return out


def _covers(x: int, node: int) -> bool:
    """Is `node` in the subtree under `x`?"""
    span = (1 << _level(x)) - 1
    return x - span <= node <= x + span


def _res(nodes: list, x: int) -> list[int]:
    """The resolution of node x: the non-blank nodes that cover its subtree."""
    if nodes[x] is not None:
        return [x] + [2 * leaf for leaf in nodes[x].get("unmerged", [])]
    if _level(x) == 0:
        return []
    return _res(nodes, _left(x)) + _res(nodes, _right(x))


def _tree_hash(nodes: list) -> bytes:
    return _h(encode(nodes))


def _ctx(gid: bytes, epoch: int, nodes: list, transcript: bytes) -> bytes:
    return _h(encode([gid, epoch, _tree_hash(nodes), transcript]))


def _blank(nodes: list, leaf: int):
    nodes[2 * leaf] = None
    for p in _dirpath(2 * leaf, _leaves(nodes)):
        nodes[p] = None
    for nd in nodes:
        if nd is not None and leaf in nd.get("unmerged", []):
            nd["unmerged"] = [u for u in nd["unmerged"] if u != leaf]


def _add(nodes: list, leaf_node: dict) -> int:
    n = _leaves(nodes)
    free = [i for i in range(n) if nodes[2 * i] is None]
    if free:
        i = free[0]
    else:
        if 2 * n > MAX_LEAVES:
            raise MLSError(f"more than {MAX_LEAVES} member devices")
        nodes.extend([None] * (2 * n))
        i, n = n, 2 * n
    nodes[2 * i] = leaf_node
    for p in _dirpath(2 * i, n):
        if nodes[p] is not None:
            nodes[p]["unmerged"] = sorted({*nodes[p]["unmerged"], i})
    return i


def leaf_node(add: dict) -> dict:
    """The leaf a verified key package makes: {"pub", "sig", "iid", "wid"}."""
    return {"pub": add["devkeys"]["kp"], "sig": add["device"], "iid": add["iid"], "wid": add["devkeys"]["wid"]}


def _where(add: dict) -> list[str]:
    w = add.get("where", [])
    return [u for u in w if isinstance(u, str)][:8] if isinstance(w, list) else []


def check_add(add: dict) -> bool:
    """An Add is a device's devkeys (with `kp`) signed by the device key it
    names, and optionally "where": the identity's locations (a hint, so
    members can read it; the identity verifies itself when fetched). Whether that device key belongs to `iid` is the caller's check
    (its grant in iid's authority); it can't reject a commit for it, since
    members who don't know iid's authority would then disagree on the order."""
    dk = add.get("devkeys") if isinstance(add, dict) else None
    return (isinstance(dk, dict) and isinstance(add.get("iid"), bytes) and isinstance(add.get("device"), bytes)
            and isinstance(dk.get("kp"), bytes) and len(dk["kp"]) == 1216 and isinstance(dk.get("wid"), bytes)
            and verify_struct(add["device"], "devkeys", dk))


# --- the key schedule ---------------------------------------------------------------------


def _secrets(joiner: bytes, ctx: bytes) -> dict:
    es = _x(joiner, b"epoch", ctx)
    return {k: _x(es, k.encode()) for k in
            ("sender data", "encryption", "exporter", "confirm", "authentication", "init", "handshake")}


def _confirm(secrets: dict, transcript: bytes) -> bytes:
    return hmac.new(secrets["confirm"], transcript, hashlib.sha256).digest()


def _install(st: dict, secrets: dict, epoch: int):
    nodes = st["nodes"]
    st["epoch"], st["init"], st["hs"] = epoch, secrets["init"], secrets["handshake"]
    st["auth"] = secrets["authentication"]
    leaves = [i for i in range(_leaves(nodes)) if nodes[2 * i] is not None]
    st["epochs"][str(epoch)] = {
        "sd": secrets["sender data"], "exporter": secrets["exporter"], "skipped": [],
        "senders": {str(i): [0, _x(secrets["encryption"], b"app", _u32(i))] for i in leaves},
        "sigs": {str(i): nodes[2 * i]["sig"] for i in leaves},
        "who": {str(i): [nodes[2 * i]["iid"], nodes[2 * i]["wid"]] for i in leaves}}
    prune_epochs(st, MAX_EPOCHS)
    _prune(st)


def prune_epochs(st: dict, keep: int = KEEP_EPOCHS, unless=()) -> list[int]:
    """Forget all but the newest `keep` epochs' secrets (except those in
    `unless`: a caller still reading them); returns the epochs dropped. A
    member catching up holds the epochs it passes through until it has read
    their messages, then prunes."""
    old = [e for e in sorted(st["epochs"], key=int)[:-keep] if int(e) not in unless] if keep else []
    for e in old:
        del st["epochs"][e]
    return [int(e) for e in old]


def _prune(st: dict):
    """Drop leave proposals whose leaf is gone (removed, or reused)."""
    nodes = st["nodes"]
    st["proposals"] = [p for p in st.get("proposals", []) if p[0] < _leaves(nodes) and nodes[2 * p[0]] is not None
                       and nodes[2 * p[0]]["wid"] == p[1]]


def export(st: dict, label: bytes) -> bytes:
    """A secret of the current epoch for `label` (from the exporter secret)."""
    return _x(st["epochs"][str(st["epoch"])]["exporter"], b"export ", label)


def leaving(st: dict) -> list[int]:
    """Leaves proposed for removal (their identity is leaving)."""
    return sorted(p[0] for p in st.get("proposals", []))

# --- creating, committing, joining --------------------------------------------------------


def create(gid: bytes, leaf: dict, leaf_seed: bytes, where: list[str] = ()) -> dict:
    """A group with one member: us, at leaf 0 ({"pub", "sig", "iid", "wid"};
    `leaf_seed` is the private part of "pub"; `where`: our locations)."""
    st = {"gid": gid, "epoch": 0, "nodes": [dict(leaf)], "me": 0, "priv": {"0": leaf_seed},
          "transcript": b"", "epochs": {}, "dir": {leaf["iid"].hex(): list(where)}}
    _install(st, _secrets(os.urandom(32), _ctx(gid, 0, st["nodes"], b"")), 0)
    return st


def directory(st: dict) -> dict[bytes, list[str]]:
    """{iid: locations} of the members' identities, as the group was told."""
    ids = {x["iid"] for x in members(st)}
    return {bytes.fromhex(k): v for k, v in st.get("dir", {}).items() if bytes.fromhex(k) in ids}


def _learn(st: dict, adds: list[dict]):
    d = st.setdefault("dir", {})
    for a in adds:
        if _where(a):
            d[a["iid"].hex()] = _where(a)
    ids = {nd["iid"].hex() for nd in st["nodes"][::2] if nd is not None}
    st["dir"] = {k: v for k, v in d.items() if k in ids}


def members(st: dict) -> list[dict]:
    """[{"leaf", "iid", "wid"}] of the group's member devices."""
    nodes = st["nodes"]
    return [{"leaf": i, "iid": nodes[2 * i]["iid"], "wid": nodes[2 * i]["wid"]}
            for i in range(_leaves(nodes)) if nodes[2 * i] is not None]


def commit(st: dict, key: SigningKey, adds: list[dict] = (), removes: list[int] = ()) -> tuple[dict, dict, dict | None]:
    """(the state once the commit is accepted, the commit message, the
    Welcome for the added devices or None). `adds`: verified key packages
    {"iid", "device", "devkeys"}; `removes`: leaf indexes. Nothing changes
    until the caller adopts the new state (after the sequencer took it)."""
    new = copy.deepcopy(st)
    gid, me, nodes = new["gid"], new["me"], new["nodes"]
    removes = sorted({*removes, *leaving(st)})  # leave proposals ride along
    for r in removes:
        if not (isinstance(r, int) and 0 <= r < _leaves(nodes) and nodes[2 * r] is not None and r != me):
            raise MLSError("can't remove that member")
        _blank(nodes, r)
    added = []
    for a in adds:
        if not check_add(a):
            raise MLSError("a key package that doesn't verify")
        added.append(_add(nodes, leaf_node(a)))
    n = _leaves(nodes)
    # the UpdatePath: a new leaf key and new keys up our direct path
    ps = os.urandom(32)
    seed = _x(ps, b"node")
    nodes[2 * me] = {**nodes[2 * me], "pub": hpke.xwing_public(seed)}
    priv, path_secrets, dp = {str(2 * me): seed}, [], _dirpath(2 * me, n)
    for p in dp:
        ps = _x(ps, b"path")
        seed = _x(ps, b"node")
        nodes[p] = {"pub": hpke.xwing_public(seed), "unmerged": []}
        priv[str(p)] = seed
        path_secrets.append(ps)
    commit_secret = _x(ps, b"path")
    info = b"coulomb-mls/v1 path" + _h(encode([gid, st["epoch"], _tree_hash(nodes)]))
    exclude, chain, path = {2 * i for i in added}, [2 * me, *dp], {"leaf": nodes[2 * me], "nodes": []}
    for i, p in enumerate(dp):
        cts = [list(hpke.seal(nodes[r]["pub"], path_secrets[i], info=info))
               for r in _res(nodes, _sibling(chain[i])) if r not in exclude]
        path["nodes"].append({"pub": nodes[p]["pub"], "cts": cts})
    content = {"gid": gid, "epoch": st["epoch"], "sender": me, "adds": list(adds), "removes": list(removes),
               "path": path}
    framed = {"content": content, "sig": key.sign("mls-commit", content)}
    transcript = _h(st["transcript"] + encode(framed))
    ctx = _ctx(gid, st["epoch"] + 1, nodes, transcript)
    joiner = _x(hpke.hkdf_extract(st["init"], commit_secret), b"joiner", ctx)
    secrets = _secrets(joiner, ctx)
    tag = _confirm(secrets, transcript)
    n12 = os.urandom(12)
    msg = {"epoch": st["epoch"], "nonce": n12,
           "ct": chacha.seal(st["hs"], n12, encode({"framed": framed, "tag": tag}), gid + _u32(st["epoch"]))}
    new["priv"], new["transcript"] = priv, transcript
    _learn(new, list(adds))
    _install(new, secrets, st["epoch"] + 1)
    welcome = None
    if added:
        gi = {"gid": gid, "epoch": st["epoch"] + 1, "nodes": nodes, "transcript": transcript, "tag": tag,
              "signer": me, "dir": new["dir"]}
        gi = key.sign_struct("mls-group-info", gi)
        n12 = os.urandom(12)
        sealed = []
        for i, a in zip(added, adds, strict=True):
            at = next(p for p in dp if _covers(p, 2 * i))  # where our paths meet
            enc, ct = hpke.seal(a["devkeys"]["kp"], encode({"joiner": joiner, "ps": path_secrets[dp.index(at)],
                                                             "at": at}), info=b"coulomb-mls/v1 welcome" + gid)
            sealed.append({"kp": kp_id(a["devkeys"]["kp"]), "enc": enc, "ct": ct})
        welcome = {"gid": gid, "nonce": n12, "gi": chacha.seal(_x(joiner, b"welcome"), n12, encode(gi), gid),
                   "secrets": sealed}
    return new, msg, welcome


def _derive_up(nodes: list, dp: list[int], start: int, ps: bytes, priv: dict) -> bytes:
    """From the path secret of dp[start], each node's key up to the root
    (checked against the public tree); returns the commit secret."""
    for p in dp[start:]:
        seed = _x(ps, b"node")
        if hpke.xwing_public(seed) != nodes[p]["pub"]:
            raise MLSError("a path secret doesn't match the tree")
        priv[str(p)] = seed
        ps = _x(ps, b"path")
    return ps


def propose_leave(st: dict, key: SigningKey) -> dict:
    """A proposal (posted to the sequencer) to remove every leaf of our
    identity; the next commit includes it."""
    gid, me, nodes = st["gid"], st["me"], st["nodes"]
    mine = [i for i in range(_leaves(nodes)) if nodes[2 * i] is not None and nodes[2 * i]["iid"] == nodes[2 * me]["iid"]]
    content = {"gid": gid, "epoch": st["epoch"], "sender": me, "propose": {"leave": mine}}
    framed = {"content": content, "sig": key.sign("mls-commit", content)}
    n12 = os.urandom(12)
    return {"epoch": st["epoch"], "nonce": n12,
            "ct": chacha.seal(st["hs"], n12, encode({"framed": framed}), gid + _u32(st["epoch"]))}


def _absorb_proposal(st: dict, content: dict) -> dict:
    new = copy.deepcopy(st)
    nodes, sender = new["nodes"], content["sender"]
    leave = content["propose"].get("leave")
    if not (isinstance(leave, list) and leave and all(
            isinstance(i, int) and 0 <= i < _leaves(nodes) and nodes[2 * i] is not None
            and nodes[2 * i]["iid"] == nodes[2 * sender]["iid"] for i in leave)):
        raise MLSError("a member may propose only its own identity's leaving")
    have = {p[0] for p in new.get("proposals", [])}
    new["proposals"] = sorted([*new.get("proposals", []), *([i, nodes[2 * i]["wid"]] for i in leave if i not in have)])
    return new


def process(st: dict, msg: dict) -> dict:
    """The state after a commit (or leave proposal) from the sequencer.
    Raises MLSError if it isn't valid for our epoch (members then skip it:
    the check is the same for every member, so all skip the same entries).
    A removed member gets {"removed": True}."""
    try:
        if msg.get("epoch") != st["epoch"]:
            raise MLSError("not for this epoch")
        gid = st["gid"]
        plain = decode(chacha.open(st["hs"], msg["nonce"], msg["ct"], gid + _u32(st["epoch"])))
        framed = plain["framed"]
        content = framed["content"]
        new = copy.deepcopy(st)
        nodes, me = new["nodes"], new["me"]
        sender = content["sender"]
        if not (content["gid"] == gid and content["epoch"] == st["epoch"] and isinstance(sender, int)
                and 0 <= sender < _leaves(nodes) and nodes[2 * sender] is not None
                and verify(nodes[2 * sender]["sig"], "mls-commit", content, framed["sig"])):
            raise MLSError("not signed by a member")
        if "propose" in content:
            return _absorb_proposal(st, content)
        tag = plain["tag"]
        for r in content["removes"]:
            if not (isinstance(r, int) and 0 <= r < _leaves(nodes) and nodes[2 * r] is not None and r != sender):
                raise MLSError("a bad remove")
            _blank(nodes, r)
        added = []
        for a in content["adds"]:
            if not check_add(a):
                raise MLSError("a key package that doesn't verify")
            added.append(_add(nodes, leaf_node(a)))
        if nodes[2 * me] is None:
            return {**new, "removed": True}
        n = _leaves(nodes)
        path, dp = content["path"], _dirpath(2 * sender, n)
        old_leaf, leaf = nodes[2 * sender], path["leaf"]
        if not (isinstance(leaf, dict) and set(leaf) == set(old_leaf)
                and all(leaf[k] == old_leaf[k] for k in old_leaf if k != "pub") and len(path["nodes"]) == len(dp)):
            raise MLSError("a bad update path")
        nodes[2 * sender] = leaf
        for p, pn in zip(dp, path["nodes"], strict=True):
            nodes[p] = {"pub": pn["pub"], "unmerged": []}
        info = b"coulomb-mls/v1 path" + _h(encode([gid, st["epoch"], _tree_hash(nodes)]))
        chain = [2 * sender, *dp]
        i = next(k for k, p in enumerate(dp) if _covers(_sibling(chain[k]), 2 * me))
        exclude = {2 * j for j in added}
        res = [r for r in _res(nodes, _sibling(chain[i])) if r not in exclude]
        j = next((k for k, r in enumerate(res) if str(r) in new["priv"]), None)
        if j is None or len(path["nodes"][i]["cts"]) != len(res):
            raise MLSError("no path secret for us")
        enc, ct = path["nodes"][i]["cts"][j]
        ps = hpke.open(new["priv"][str(res[j])], enc, ct, info=info)
        priv = {k: v for k, v in new["priv"].items() if int(k) not in chain and nodes[int(k)] is not None}
        commit_secret = _derive_up(nodes, dp, i, ps, priv)
        transcript = _h(st["transcript"] + encode(framed))
        ctx = _ctx(gid, st["epoch"] + 1, nodes, transcript)
        secrets = _secrets(_x(hpke.hkdf_extract(st["init"], commit_secret), b"joiner", ctx), ctx)
        if not hmac.compare_digest(_confirm(secrets, transcript), tag):
            raise MLSError("the confirmation tag doesn't match")
    except MLSError:
        raise
    except (CryptoError, ValueError, KeyError, TypeError, IndexError, AttributeError, StopIteration) as e:
        raise MLSError(f"a bad commit: {e}") from None
    new["priv"], new["transcript"] = priv, transcript
    _learn(new, content["adds"])
    _install(new, secrets, st["epoch"] + 1)
    return new


def join(welcome: dict, kps: dict[bytes, tuple[bytes, bytes]]) -> dict | None:
    """The state a Welcome gives us; `kps`: {kp_id: (seed, pub)} of our key
    packages. None if it isn't for us; raises MLSError if it is but is bad."""
    mine = next((s for s in welcome.get("secrets", []) if s.get("kp") in kps), None)
    if mine is None:
        return None
    seed, pub = kps[mine["kp"]]
    gid = welcome["gid"]
    try:
        sec = decode(hpke.open(seed, mine["enc"], mine["ct"], info=b"coulomb-mls/v1 welcome" + gid))
        gi = decode(chacha.open(_x(sec["joiner"], b"welcome"), welcome["nonce"], welcome["gi"], gid))
        nodes, signer = gi["nodes"], gi["signer"]
        if not (gi["gid"] == gid and nodes[2 * signer] is not None
                and verify_struct(nodes[2 * signer]["sig"], "mls-group-info", gi)):
            raise MLSError("the group info isn't signed by a member")
        me = next(i for i in range(_leaves(nodes)) if nodes[2 * i] is not None and nodes[2 * i]["pub"] == pub)
        ctx = _ctx(gid, gi["epoch"], nodes, gi["transcript"])
        secrets = _secrets(sec["joiner"], ctx)
        if not hmac.compare_digest(_confirm(secrets, gi["transcript"]), gi["tag"]):
            raise MLSError("the confirmation tag doesn't match")
        priv = {str(2 * me): seed}
        dp = _dirpath(2 * me, _leaves(nodes))
        _derive_up(nodes, dp, dp.index(sec["at"]), sec["ps"], priv)
    except MLSError:
        raise
    except (CryptoError, ValueError, KeyError, TypeError, IndexError, StopIteration) as e:
        raise MLSError(f"a bad welcome: {e}") from None
    d = gi.get("dir")
    st = {"gid": gid, "epoch": gi["epoch"], "nodes": nodes, "me": me, "priv": priv, "transcript": gi["transcript"],
          "epochs": {}, "dir": d if isinstance(d, dict) else {}}
    _install(st, secrets, gi["epoch"])
    return st


# --- application messages -----------------------------------------------------------------


def tag(st: dict, epoch: int, week: int) -> bytes | None:
    """The tag of the group's messages in `epoch` and `week` (from the
    epoch's exporter secret); None for an epoch we no longer hold."""
    ep = st["epochs"].get(str(epoch))
    return _x(ep["exporter"], b"tag", week.to_bytes(8, "big"), 16) if ep else None


def encrypt(st: dict, key: SigningKey, pt: bytes, aad: bytes = b"") -> tuple[dict, dict]:
    """(new state, message) for the current epoch."""
    new = copy.deepcopy(st)
    gid, e, me = new["gid"], new["epoch"], new["me"]
    ep = new["epochs"][str(e)]
    gen, chain = ep["senders"][str(me)]
    ep["senders"][str(me)] = [gen + 1, _x(chain, b"next")]
    signed = {"gid": gid, "epoch": e, "sender": me, "gen": gen, "pt": _h(pt), "aad": _h(aad)}
    n12 = os.urandom(12)
    sd = n12 + chacha.seal(ep["sd"], n12, encode([me, gen]), gid + _u32(e))
    ct = chacha.seal(_x(chain, b"key"), _x(chain, b"nonce", n=12),
                     encode({"pt": pt, "sig": key.sign("mls-message", signed)}), gid + _u32(e) + aad)
    return new, {"epoch": e, "sd": sd, "ct": ct}


def decrypt(st: dict, msg: dict, aad: bytes = b"") -> tuple[dict, int, bytes] | None:
    """(new state, sender leaf, plaintext); None if it isn't ours to open
    (another group, an epoch we don't hold, our own message). Raises
    MLSError if the sender data opens but the message doesn't."""
    try:
        e = msg["epoch"]
        ep = st["epochs"].get(str(e))
        if ep is None:
            return None
        gid = st["gid"]
        sender, gen = decode(chacha.open(ep["sd"], msg["sd"][:12], msg["sd"][12:], gid + _u32(e)))
    except (CryptoError, ValueError, KeyError, TypeError, AttributeError):
        return None
    if sender == st["me"] or str(sender) not in ep["senders"] or not isinstance(gen, int) or gen < 0:
        return None
    new = copy.deepcopy(st)
    ep = new["epochs"][str(e)]
    cur, chain = ep["senders"][str(sender)]
    if gen < cur:
        hit = next((s for s in ep["skipped"] if s[0] == sender and s[1] == gen), None)
        if hit is None:
            return None  # already read
        ep["skipped"].remove(hit)
        ck = hit[2]
    else:
        if gen - cur > MAX_SKIP:
            raise MLSError("too many skipped messages")
        while cur < gen:
            ep["skipped"].append([sender, cur, chain])
            chain, cur = _x(chain, b"next"), cur + 1
        del ep["skipped"][:-MAX_SKIPPED]
        ck = chain
        ep["senders"][str(sender)] = [gen + 1, _x(chain, b"next")]
    try:
        body = decode(chacha.open(_x(ck, b"key"), _x(ck, b"nonce", n=12), msg["ct"], gid + _u32(e) + aad))
        pt = body["pt"]
        signed = {"gid": gid, "epoch": e, "sender": sender, "gen": gen, "pt": _h(pt), "aad": _h(aad)}
        if not verify(ep["sigs"][str(sender)], "mls-message", signed, body["sig"]):
            raise MLSError("a message not signed by its sender")
    except MLSError:
        raise
    except (CryptoError, ValueError, KeyError, TypeError) as err:
        raise MLSError(f"a message failed to open: {err}") from None
    return new, sender, pt
