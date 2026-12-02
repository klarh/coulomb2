"""M0: canonical CBOR, domain-separated hashing/signing, IDs, ordered keys."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from coulomb.codec import CodecError, decode, encode
from coulomb.crypto import SigningKey, tagged_hash, verify, verify_struct
from coulomb.ids import (
    ckey,
    entity_key,
    entity_of_key,
    object_id,
    object_text,
    parse_object,
    prefix_range,
    unckey,
)

values = st.recursive(
    st.none() | st.booleans() | st.integers(-(2**63), 2**63 - 1) | st.binary(max_size=40) | st.text(max_size=20),
    lambda c: st.lists(c, max_size=5) | st.dictionaries(st.text(max_size=8), c, max_size=5),
    max_leaves=30,
)


@given(values)
def test_roundtrip_and_canonical(v):
    b = encode(v)
    assert decode(b) == v
    assert encode(decode(b)) == b


@pytest.mark.parametrize(
    "hexstr,why",
    [
        ("1817", "non-shortest uint"),
        ("190017", "non-shortest uint16"),
        ("5f4100ff", "indefinite bytes"),
        ("9fff", "indefinite array"),
        ("c11a00000000", "tag"),
        ("f93c00", "half float"),
        ("fb3ff0000000000000", "double"),
        ("f7", "undefined"),
        ("a2616201616101", "unsorted map keys"),
        ("a2616101616102", "duplicate map keys"),
        ("a10101", "non-text map key"),
        ("62c328", "invalid utf-8"),
        ("0000", "trailing bytes"),
        ("1bffffffffffffffff", "uint above int64"),
        ("3bffffffffffffffff", "negint below int64"),
        ("5a00010000", "truncated"),
        ("9a7fffffff", "huge array length"),
    ],
)
def test_rejects_noncanonical(hexstr, why):
    with pytest.raises(CodecError):
        decode(bytes.fromhex(hexstr))


def test_rejects_deep_nesting_and_size():
    v = []
    for _ in range(40):
        v = [v]
    with pytest.raises(CodecError):
        encode(v)
    with pytest.raises(CodecError):
        decode(b"\x81" * 40 + b"\x80")
    with pytest.raises(CodecError):
        decode(encode(b"x" * 100), max_size=50)


def test_encode_rejects_unsupported():
    for bad in (1.5, {1: 2}, 2**64, set()):
        with pytest.raises(CodecError):
            encode(bad)


def test_map_key_order_is_length_first():
    assert encode({"bb": 1, "a": 2, "c": 3}) == bytes.fromhex("a3616102616303626262 01".replace(" ", ""))


def test_domain_separation():
    assert tagged_hash("object", b"x") != tagged_hash("commit", b"x")
    k = SigningKey.generate()
    body = {"a": 1}
    sig = k.sign("commit", body)
    assert verify(k.public, "commit", body, sig)
    assert not verify(k.public, "checkpoint", body, sig)
    assert not verify(k.public, "commit", {"a": 2}, sig)
    s = k.sign_struct("authority", body)
    assert verify_struct(k.public, "authority", s)
    assert not verify_struct(SigningKey.generate().public, "authority", s)
    with pytest.raises(ValueError):
        tagged_hash("not-a-domain", b"")


def test_unknown_algorithm_rejected():
    k = SigningKey.generate()
    sig = k.sign("commit", {})
    assert not verify(b"\x02" + k.public[1:], "commit", {}, sig)
    assert not verify(k.public, "commit", {}, b"\x02" + sig[1:])
    with pytest.raises(ValueError):
        object_id(b"\x09" + bytes(32), "blob", b"")


def test_object_ids_are_owner_and_kind_scoped():
    a, b = tagged_hash("identity-genesis", b"a"), tagged_hash("identity-genesis", b"b")
    assert object_id(a, "blob", b"x") != object_id(b, "blob", b"x")
    assert object_id(a, "blob", b"x")[33:] != object_id(b, "blob", b"x")[33:]
    assert object_id(a, "blob", b"x") != object_id(a, "record", b"x")
    big = b"z" * 100_000
    assert object_id(a, "blob", big) == a + tagged_hash("object", encode([a, "blob", big]))
    oid = object_id(a, "record", encode({"type": "t"}))
    assert parse_object(object_text(oid)) == oid


key_elems = st.lists(st.integers(0, 2**64 - 1) | st.binary(max_size=6) | st.text(max_size=4), max_size=4)


def _sortkey(t):
    return [(0, e) if isinstance(e, int) else (1, e) if isinstance(e, bytes) else (2, e.encode()) for e in t]


@given(key_elems, key_elems)
def test_ckey_order_preserving(a, b):
    ka, kb = ckey(*a), ckey(*b)
    assert unckey(ka) == tuple(a)
    if _sortkey(a) < _sortkey(b):
        assert ka < kb
    elif _sortkey(a) == _sortkey(b):
        assert ka == kb


@given(key_elems, key_elems)
def test_ckey_prefix_range(prefix, rest):
    lo, hi = prefix_range(ckey(*prefix))
    assert lo <= ckey(*prefix, *rest) < hi


def test_entity_keys():
    owner = tagged_hash("identity-genesis", b"o")
    oid = object_id(owner, "record", b"\x00\x00")
    assert entity_of_key(entity_key(oid)) == oid
    assert entity_of_key(ckey("reply", b"\x00x", 5, *[oid[:33], oid[33:]])) == oid


def test_vectors_stable():
    """Wire-format changes must be deliberate: regenerate tests/vectors/v6.json."""
    import json
    from pathlib import Path

    from .vectors import generate

    assert generate() == json.loads((Path(__file__).parent / "vectors" / "v6.json").read_text())
