"""Deterministic cross-implementation test vectors.

    python -m tests.vectors > tests/vectors/v6.json   # regenerate (only on purpose!)

v4 = hashing/signing domains coulomb/v1 (unchanged, plus `admin`) + checkpoint
rules @3: compact archive entries and entry-carrying core indexes (@2), fold
precedence (at, op_id) so an archive entry folds with later ops on its own
(`fold`), scoped/inbox writer grants, the retired-writers chain, and (v4)
admin certificates: an envelope whose authority an admin signed, with a
`revoked` set (`admin_envelope`), and content-addressed checkpoint paths.
v5: genesis v2 commits to a recovery policy's hash (C.P); a recovery event
(`recovery`) replaces the controller certificate; envelopes carry `chain`.
v6: tree nodes are [level, entries] with front-coded keys (`tree.node_hex`),
so every root changes. (Packs are zlib streams now: their bytes depend on
the compressor, so they have no vector; a pack is named by the hash of the
bytes served.)

Byte strings are hex. Other implementations should reproduce every value.
"""

import json

from coulomb.checkpoint import RULE_FULL, RULE_MINE
from coulomb.codec import encode
from coulomb.crypto import SigningKey, tagged_hash
from coulomb.identity import (
    identity_id,
    make_admin_cert,
    make_authority,
    make_envelope,
    make_genesis,
    make_recovery,
    make_retired,
    make_writer_grant,
    recovery_digest,
    share,
    threshold,
)
from coulomb.ids import ckey, object_id, object_text, split_oid
from coulomb.index import Entity, links_rule, time_rule, wire_entry
from coulomb.tree import MemoryNodes, boundary, build, encode_node
from coulomb.writer import make_commit, op_create

SEEDS = [bytes([i]) * 32 for i in range(1, 5)]


def _hex(v):
    if isinstance(v, bytes):
        return v.hex()
    if isinstance(v, list):
        return [_hex(x) for x in v]
    if isinstance(v, dict):
        return {k: _hex(x) for k, x in v.items()}
    return v


def generate() -> dict:
    out: dict = {}
    out["cbor"] = [
        {"value": "map {bb:1,a:2,c:3}", "hex": encode({"bb": 1, "a": 2, "c": 3}).hex()},
        {"value": "-1", "hex": encode(-1).hex()},
        {"value": "2^32", "hex": encode(2**32).hex()},
        {"value": "[b'', '', null, true, false]", "hex": encode([b"", "", None, True, False]).hex()},
    ]
    out["tagged_hash"] = [
        {"domain": d, "data": "616263", "digest": tagged_hash(d, b"abc").hex()} for d in ("object", "commit")
    ]
    rec, ctl, wk, pub = (SigningKey(s) for s in SEEDS)
    out["keys"] = [{"seed": s.hex(), "public": SigningKey(s).public.hex()} for s in SEEDS]
    out["signature"] = {
        "seed": SEEDS[0].hex(), "domain": "commit", "body_cbor": encode({"a": 1}).hex(),
        "sig": rec.sign("commit", {"a": 1}).hex(),
    }
    policy = threshold(1, [share(rec.public), {"location": "https://alice.example/"}])
    g = make_genesis(policy, ctl.public, ["https://alice.example/"], 1_700_000_000_000, nonce=bytes(16))
    iid = identity_id(g)
    out["genesis"] = {"cbor": encode(g).hex(), "identity_id": iid.hex(), "policy_cbor": encode(policy).hex()}
    nxt = threshold(1, [share(pub.public)])
    ev = make_recovery(iid, 1, iid, policy, wk.public, nxt, [], 1_700_000_000_001, [rec])
    out["recovery"] = {"cbor": encode(ev).hex(), "digest": recovery_digest(ev).hex()}
    wid = bytes(range(16))
    auth = make_authority(iid, 0, 0, g["locations"], {wid: make_writer_grant(wk.public, "phone", 1)},
                          {pub.public: ["*"]}, None, 1, ctl)
    out["authority"] = {"cbor": encode(auth).hex()}
    record = {"type": "coulomb.microblog.post@1", "text": "hello", "nonce": bytes(16)}
    rid = object_id(iid, "record", encode(record))
    out["record"] = {"cbor": encode(record).hex(), "object_id": rid.hex(), "text": object_text(rid)}
    out["blob"] = {"data": "00ff", "object_id": object_id(iid, "blob", b"\x00\xff").hex()}
    c = make_commit(iid, wid, 1, None, 2, [op_create(rid, 2)], wk)
    out["commit"] = {"cbor": encode(c).hex()}
    out["ckey"] = [
        {"elements": ["reply", "0x00ab00", 5], "hex": ckey("reply", b"\x00\xab\x00", 5).hex()},
    ]
    oid2 = object_id(iid, "record", encode({**record, "text": "edited"}))
    opd = c["ops"][0]
    from coulomb.writer import op_id

    o1 = op_id(iid, opd)
    live = {"s": "live", "v": rid, "c": 2, "m": 2, "op": o1}
    edited = {"s": "live", "v": oid2, "c": 2, "m": 7, "op": o1}
    dead = {"s": "del", "op": o1, "d": 9}
    out["rules"] = [RULE_MINE, RULE_FULL]
    # fold on top of a checkpoint entry: base `edited` + a later edit and an
    # earlier duplicate create (c moves back, the value follows the later edit)
    from coulomb.fold import AcceptedOp, fold

    late = {"op": "edit", "e": rid, "v": rid, "at": 8}
    dup = {"op": "create", "v": rid, "at": 1}
    merged = fold([AcceptedOp(late, wid, op_id(iid, late)), AcceptedOp(dup, wid, op_id(iid, dup))], base=edited)
    out["fold"] = {"base": _hex(edited), "ops": [_hex(late), _hex(dup)], "result": _hex(merged)}
    out["writer_grant"] = _hex(make_writer_grant(wk.public, "web", 3, inbox=["https://inbox.example/w/"],
                                                 scope={"types": ["coulomb.microblog.*"], "delete": False}))
    rd, rbody = make_retired(iid, None, {wid: make_writer_grant(wk.public, "old", 1, end=[1, b"\x01" * 33])})
    out["retired"] = {"cbor": encode(rbody).hex(), "digest": rd.hex()}
    # v4: the controller certifies an admin (key SEEDS[3]); the admin signs rev 1,
    # revoking another key; checkpoint files are named by digest
    adm = SigningKey(SEEDS[3])
    cert = make_admin_cert(iid, 0, adm.public, "laptop", 4, ctl)
    auth1 = make_authority(iid, 0, 1, g["locations"], {wid: make_writer_grant(wk.public, "phone", 1)},
                           {pub.public: ["*"], adm.public: ["mine"]}, None, 5, adm, revoked=[rec.public])
    out["admin_envelope"] = {"cbor": encode(make_envelope(g, None, auth1, cert)).hex()}
    from coulomb import layout

    out["checkpoint_path"] = {"digest": ("01" + "ab" * 32), "path": layout.view_checkpoint("mine", b"\x01" + b"\xab" * 32)}
    out["archive_entry"] = [
        {"entity": rid.hex(), "expanded": _hex(e), "wire_cbor": encode(wire_entry(rid, e)).hex()}
        for e in (live, edited, dead)
    ]
    ent = Entity(rid, iid, live, {**record, "links": [["reply", rid]]})
    out["core_index"] = [
        {"map": r.name, "key": k.hex(), "value_cbor": encode(v).hex()}
        for r in (time_rule, links_rule) for k, v in r.fn(ent)
    ]
    assert split_oid(rid)[0] == iid
    entries = [(ckey("k", i), i) for i in range(200)]
    s = MemoryNodes()
    out["tree"] = {
        "entries": "ckey('k', i) -> i for i in 0..199",
        "q": 32,
        "root": build(entries, s.put).hex(),
        "nodes": len(s.nodes),
        "boundaries_level0": [i for i, (k, _) in enumerate(entries) if boundary(0, k)],
        # a node's bytes: [level, entries], keys front-coded ([shared, rest, value])
        "node_hex": encode_node(0, [[ckey("k", i), i] for i in range(3)]).hex(),
    }
    return out


if __name__ == "__main__":
    print(json.dumps(generate(), indent=1, sort_keys=True))
