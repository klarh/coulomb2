"""Recorded encryption suite 1 (coulomb.suites): things sealed once, kept in
tests/vectors/suite1.cbor, that this code must open forever
(tests/test_suites.py). Sealing is randomized, so these are recordings, not
derivations: never regenerate the file for suite 1. A new suite gets its own
script and file.

    python -m tests.vectors_suite1   # writes tests/vectors/suite1.cbor if it isn't there
"""

import os
import sys
from pathlib import Path

from coulomb import box, circle, hpke, mlkem, mls, ratchet, x25519
from coulomb.codec import encode
from coulomb.crypto import SigningKey
from coulomb.vault import Vault

OUT = Path(__file__).parent / "vectors" / "suite1.cbor"
INNER = {"type": "test.note@1", "text": "sealed with suite 1"}


def record() -> dict:
    iid = bytes(range(33))
    out = {"suite": 1, "inner": INNER}

    sk = hpke.xwing_generate()
    enc, ct = hpke.seal(hpke.xwing_public(sk), b"hpke plaintext", info=b"info", aad=b"aad")
    out["hpke"] = {"sk": sk, "enc": enc, "ct": ct, "info": b"info", "aad": b"aad", "pt": b"hpke plaintext"}

    entry, (n, xsk, tsk) = box.new_box_key(1)
    tag = box.pair_tag(tsk, entry["tag"], 1, 1)
    out["box"] = {"iid": iid, "keyring": [[n, xsk, tsk]], "record": box.seal_record(iid, entry, tag, INNER)}

    kid, key = os.urandom(16), os.urandom(32)
    out["own"] = {"iid": iid, "kid": kid, "key": key, "record": box.seal_own(iid, kid, key, INNER)}

    k = os.urandom(32)
    out["circle"] = {"k": k, "author": iid,
                     "record": circle.seal(k, iid, circle.content_tag(k, iid), INNER)}

    bct, bkey = box.seal_blob(b"blob bytes")
    out["blob"] = {"key": bkey, "ct": bct, "data": b"blob bytes"}

    master = os.urandom(32)
    out["vault"] = {"master": master, "aad": b"coulomb/test", "sealed": Vault(master).seal(b"vault bytes", b"coulomb/test"),
                    "data": b"vault bytes"}

    ik_a, ik_b, spk, pq = x25519.generate(), x25519.generate(), x25519.generate(), mlkem.generate()
    bundle = {"ik": x25519.public(ik_b), "spk": [b"s", x25519.public(spk)], "pqspk": [b"p", mlkem.public(pq)]}
    a = ratchet.initiate(ik_a, b"A" * 16, b"B" * 16, bundle)
    a, header, rct = ratchet.encrypt(a, b"ratchet plaintext", b"ad")
    out["ratchet"] = {"ik_b": ik_b, "spk": spk, "pq": pq, "init": a["init"], "header": header, "ct": rct,
                      "ad": b"ad", "pt": b"ratchet plaintext"}

    fk, fkp, fwid = SigningKey.generate(), hpke.xwing_generate(), os.urandom(16)
    st = mls.create(b"G" * 16, {"pub": hpke.xwing_public(fkp), "sig": fk.public, "iid": b"I" * 16, "wid": fwid}, fkp)
    jk, jkp, jwid = SigningKey.generate(), hpke.xwing_generate(), os.urandom(16)
    dk = jk.sign_struct("devkeys", {"wid": jwid, "kp": hpke.xwing_public(jkp)})
    st, _commit, welcome = mls.commit(st, fk, adds=[{"iid": b"J" * 16, "device": jk.public, "devkeys": dk}])
    st, msg = mls.encrypt(st, fk, b"group plaintext", b"aad")
    out["mls"] = {"welcome": welcome, "kp": jkp, "msg": msg, "aad": b"aad", "pt": b"group plaintext"}
    return out


if __name__ == "__main__":
    if OUT.exists() and "--force" not in sys.argv:
        sys.exit(f"{OUT} exists: suite 1's recording is kept as it is")
    OUT.write_bytes(encode(record()))
    print(f"wrote {OUT}")
