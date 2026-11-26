"""Deterministic cross-implementation test vectors.

    python -m tests.vectors > tests/vectors/v1.json   # regenerate (only on purpose!)

Byte strings are hex. Other implementations should reproduce every value.
"""

import json

from coulomb.codec import encode
from coulomb.crypto import SigningKey, tagged_hash
from coulomb.identity import identity_id, make_authority, make_genesis, make_writer_grant
from coulomb.ids import ckey, object_id, object_text
from coulomb.tree import MemoryNodes, boundary, build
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
    g = make_genesis([rec.public], 1, ctl.public, ["https://alice.example/"], 1_700_000_000_000, nonce=bytes(16))
    iid = identity_id(g)
    out["genesis"] = {"cbor": encode(g).hex(), "identity_id": iid.hex()}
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
    entries = [(ckey("k", i), i) for i in range(200)]
    s = MemoryNodes()
    out["tree"] = {
        "entries": "ckey('k', i) -> i for i in 0..199",
        "q": 32,
        "root": build(entries, s.put).hex(),
        "nodes": len(s.nodes),
        "boundaries_level0": [i for i, (k, _) in enumerate(entries) if boundary(0, k)],
    }
    return out


if __name__ == "__main__":
    print(json.dumps(generate(), indent=1, sort_keys=True))
