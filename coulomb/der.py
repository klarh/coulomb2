"""Just enough DER to read the private keys push platforms hand out: PEM
"PRIVATE KEY" (PKCS #8) holding an EC P-256 key (an APNs .p8 file) or an RSA
key (a Firebase service account's)."""

from __future__ import annotations

import base64
import re

EC_OID = bytes.fromhex("2a8648ce3d0201")  # 1.2.840.10045.2.1 id-ecPublicKey
P256_OID = bytes.fromhex("2a8648ce3d030107")  # 1.2.840.10045.3.1.7 prime256v1
RSA_OID = bytes.fromhex("2a864886f70d010101")  # 1.2.840.113549.1.1.1 rsaEncryption


def _tlv(data: bytes, i: int) -> tuple[int, bytes, int]:
    """(tag, value, next index) of the element at `i`."""
    tag, n = data[i], data[i + 1]
    i += 2
    if n & 0x80:
        k = n & 0x7F
        n, i = int.from_bytes(data[i:i + k], "big"), i + k
    if i + n > len(data):
        raise ValueError("truncated DER")
    return tag, data[i:i + n], i + n


def items(data: bytes) -> list[tuple[int, bytes]]:
    """The elements of a constructed value, as (tag, value)."""
    out, i = [], 0
    while i < len(data):
        tag, val, i = _tlv(data, i)
        out.append((tag, val))
    return out


def pem(text: str, label: str = "PRIVATE KEY") -> bytes:
    m = re.search(rf"-----BEGIN {label}-----(.*?)-----END {label}-----", text, re.DOTALL)
    if m is None:
        raise ValueError(f"no {label} in it")
    return base64.b64decode("".join(m.group(1).split()))


def private_key(text: str) -> tuple[str, object]:
    """("ec", d: int) or ("rsa", (n, e, d, p, q, dp, dq, qinv)) from a PKCS #8 PEM."""
    (tag, top), = items(pem(text))
    parts = items(top)
    if tag != 0x30 or len(parts) < 3 or parts[1][0] != 0x30 or parts[2][0] != 0x04:
        raise ValueError("not a PKCS #8 private key")
    alg = [v for t, v in items(parts[1][1]) if t == 0x06]
    inner = parts[2][1]
    if alg and alg[0] == EC_OID:
        if alg[1:] and alg[1] != P256_OID:
            raise ValueError("an EC key, but not on P-256")
        (_, ec), = items(inner)
        key = [v for t, v in items(ec) if t == 0x04]
        return "ec", int.from_bytes(key[0], "big")
    if alg and alg[0] == RSA_OID:
        (_, seq), = items(inner)
        nums = [int.from_bytes(v, "big") for t, v in items(seq) if t == 0x02]
        if len(nums) < 9:
            raise ValueError("an incomplete RSA key")
        return "rsa", tuple(nums[1:9])
    raise ValueError("neither an EC P-256 nor an RSA key")
