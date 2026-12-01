"""Reading QR codes (coulomb_app.qrscan, coulomb_app.scan): modules to text
with error correction, pictures turned and in perspective, PNG pictures.
(Also checked, outside the suite, against codes another encoder made at
every level and version, and photos via Pillow.)"""

import math
import random
import struct
import zlib

import pytest

from coulomb_app import qr, qrscan, scan

TEXT = "COULOMB-DEVICE:" + "AB23Q7XZ" * 30


def render(m, scale=4, angle=0.0, persp=0.0, noise=0, seed=0):
    """A grayscale picture of a code: turned, in perspective, noisy."""
    rnd = random.Random(seed)
    n, border = len(m), 4
    side = (n + 2 * border) * scale
    w = h = int(side * 1.9)
    out = bytearray(w * h)
    ca, sa = math.cos(angle), math.sin(angle)
    for y in range(h):
        for x in range(w):
            dx, dy = x - w / 2, y - h / 2
            k = 1 + persp * dy / h
            dx, dy = dx / k, dy / k
            u, v = ca * dx + sa * dy + side / 2, -sa * dx + ca * dy + side / 2
            mx, my = int(u // scale) - border, int(v // scale) - border
            val = 30 if 0 <= mx < n and 0 <= my < n and m[my][mx] else 220
            out[y * w + x] = max(0, min(255, val + (rnd.randint(-noise, noise) if noise else 0)))
    return w, h, bytes(out)


def test_modules_and_error_correction():
    for t in ("HELLO", "hello, world", TEXT, "x" * 700):
        assert qrscan.decode_modules(qr.encode(t)) == t
    m = qr.encode(TEXT)
    g = qr._Grid((len(m) - 17) // 4)
    g.function_patterns()
    cells = [(x, y) for y in range(len(m)) for x in range(len(m)) if not g.fn[y][x]]
    rnd = random.Random(1)
    for x, y in rnd.sample(cells, 30):
        m[y][x] = not m[y][x]
    assert qrscan.decode_modules(m) == TEXT  # corrected


@pytest.mark.parametrize(("angle", "persp", "noise"), [(0, 0, 0), (0.4, 0, 40), (2.6, 0.15, 20), (4.4, -0.2, 0)])
def test_pictures(angle, persp, noise):
    m = qr.encode(TEXT)
    assert qrscan.scan(*render(m, angle=angle, persp=persp, noise=noise)) == TEXT


def test_light_on_dark_and_nothing():
    w, h, g = render(qr.encode("HELLO AGAIN"), scale=5)
    assert qrscan.scan(w, h, bytes(255 - v for v in g)) == "HELLO AGAIN"
    assert qrscan.scan(64, 64, bytes(64 * 64)) is None


def _png(w, h, rgb_rows, filters):
    """An RGB PNG using the given row filters (as other encoders do)."""
    raw, prev = bytearray(), bytes(w * 3)
    for row, f in zip(rgb_rows, filters, strict=True):
        enc = bytearray(len(row))
        for x in range(len(row)):
            a = row[x - 3] if x >= 3 else 0
            b, c = prev[x], prev[x - 3] if x >= 3 else 0
            pred = (0, a, b, (a + b) // 2, a if abs(b - c) <= abs(a - c) and abs(b - c) <= abs(a + b - 2 * c)
                    else b if abs(a - c) <= abs(a + b - 2 * c) else c)[f]
            enc[x] = (row[x] - pred) & 255
        raw += bytes([f]) + enc
        prev = row

    def chunk(k, d):
        return struct.pack(">I", len(d)) + k + d + struct.pack(">I", zlib.crc32(k + d))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw))) + chunk(b"IEND", b""))


def test_png_screenshot_with_every_filter():
    w, h, g = render(qr.encode(TEXT), scale=3, angle=0.1)
    rows = [bytes(v for p in g[y * w:(y + 1) * w] for v in (p, p, min(255, p + 10))) for y in range(h)]
    data = _png(w, h, rows, [y % 5 for y in range(h)])
    assert scan.png_gray(data)[2][:w] == bytes(((p * 77 + p * 150 + min(255, p + 10) * 29) >> 8) for p in g[:w])
    assert scan.from_picture(data) == TEXT
    with pytest.raises(scan.PictureError):
        scan.from_picture(b"GIF89a not a picture")
