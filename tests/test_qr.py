"""The QR encoder (coulomb_app.qr): structure a reader relies on. (Checked
against an independent decoder and another encoder while it was written:
the codes scan; see the commit that added it.)"""

import struct
import zlib

import pytest

from coulomb_app import qr


def bch_ok(bits: int) -> bool:
    """The 15 format bits carry a valid BCH code (after unmasking)."""
    v = bits ^ 0x5412
    rem = v >> 10
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return (v & 0x3FF) == (rem & 0x3FF)


@pytest.mark.parametrize("text", ["HELLO WORLD", "hello", "COULOMB-DEVICE:" + "AB23" * 120, "x" * 1000])
def test_structure(text):
    m = qr.encode(text)
    n = len(m)
    ver = (n - 17) // 4
    assert n == ver * 4 + 17 and all(len(r) == n for r in m)
    for cx, cy in ((3, 3), (n - 4, 3), (3, n - 4)):  # finder patterns: dark ring, light ring, dark core
        assert m[cy][cx] and m[cy - 3][cx - 3] and not m[cy - 2][cx - 2] and m[cy - 1][cx - 1]
    assert all(m[6][i] == (i % 2 == 0) for i in range(8, n - 8))  # timing
    assert m[n - 8][8]  # the dark module
    first = [m[i][8] for i in range(6)] + [m[7][8], m[8][8], m[8][7]] + [m[8][14 - i] for i in range(9, 15)]
    bits = sum(int(b) << i for i, b in enumerate(first))
    assert bch_ok(bits) and (bits ^ 0x5412) >> 13 == qr.FORMAT_M  # level M
    second = [m[8][n - 1 - i] for i in range(8)] + [m[n - 15 + i][8] for i in range(8, 15)]
    assert sum(int(b) << i for i, b in enumerate(second)) == bits  # both copies agree


def test_alphanumeric_is_smaller_and_limits():
    code = "coulomb-device:" + "ab23" * 120
    assert len(qr.encode(code.upper())) < len(qr.encode(code))
    with pytest.raises(qr.QRError):
        qr.encode("x" * 3000)


def test_png():
    m = qr.encode("HELLO")
    data = qr.png(m, scale=3, border=4)
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    w, h = struct.unpack(">II", data[16:24])
    assert w == h == (len(m) + 8) * 3
    raw = zlib.decompress(data[data.index(b"IDAT") + 4:data.index(b"IEND") - 8])
    rows = [raw[i * (w + 1) + 1:(i + 1) * (w + 1)] for i in range(h)]
    assert rows[4 * 3][4 * 3] == 0 and rows[0][0] == 255  # the top-left finder's corner is dark; the border light
