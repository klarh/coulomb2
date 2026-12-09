"""Scanning an add-device code from a picture (a photo, a screenshot). The
QR decoding itself is `qrscan`.

  * `from_picture(bytes)`: PNG is read here (screenshots: no dependency);
    other formats (a camera's JPEG/HEIC) need Pillow.
"""

from __future__ import annotations

import struct
import zlib

from . import qrscan

MAX_SIDE = 1000  # pictures are scaled down to this before scanning (pure Python is slow)


class PictureError(ValueError):
    pass


def png_gray(data: bytes) -> tuple[int, int, bytes]:
    """(width, height, gray pixels) of an 8-bit, non-interlaced PNG."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise PictureError("not a PNG")
    pos, idat, palette = 8, [], None
    w = h = depth = ctype = interlace = 0
    while pos + 8 <= len(data):
        n, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + n]
        pos += 12 + n
        if kind == b"IHDR":
            w, h, depth, ctype, _, _, interlace = struct.unpack(">IIBBBBB", body)
        elif kind == b"PLTE":
            palette = body
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
    if depth != 8 or interlace or ctype not in (0, 2, 3, 4, 6):
        raise PictureError("an unusual PNG (take a screenshot instead)")
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ctype]
    raw = zlib.decompress(b"".join(idat))
    stride = w * channels
    prev = bytearray(stride)
    gray = bytearray(w * h)
    i = 0
    for y in range(h):
        f = raw[i]
        line = bytearray(raw[i + 1:i + 1 + stride])
        i += 1 + stride
        for x in range(stride):
            a = line[x - channels] if x >= channels else 0
            b = prev[x]
            if f == 1:
                line[x] = (line[x] + a) & 255
            elif f == 2:
                line[x] = (line[x] + b) & 255
            elif f == 3:
                line[x] = (line[x] + (a + b) // 2) & 255
            elif f == 4:
                c = prev[x - channels] if x >= channels else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[x] = (line[x] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        prev = line
        row = gray[y * w:(y + 1) * w]
        for x in range(w):
            if ctype in (0, 4):
                row[x] = line[x * channels]
            elif ctype == 3:
                k = line[x] * 3
                r, g, bl = palette[k:k + 3] if palette else (0, 0, 0)
                row[x] = (r * 77 + g * 150 + bl * 29) >> 8
            else:
                o = x * channels
                row[x] = (line[o] * 77 + line[o + 1] * 150 + line[o + 2] * 29) >> 8
        gray[y * w:(y + 1) * w] = row
    return w, h, bytes(gray)


def shrink(w: int, h: int, gray: bytes, side: int = MAX_SIDE) -> tuple[int, int, bytes]:
    """Scaled down (by whole steps, averaging) to at most `side` pixels."""
    step = -(-max(w, h) // side)
    if step <= 1:
        return w, h, gray
    nw, nh = w // step, h // step
    out = bytearray(nw * nh)
    area = step * step
    for y in range(nh):
        for x in range(nw):
            s = 0
            for dy in range(step):
                base = (y * step + dy) * w + x * step
                s += sum(gray[base:base + step])
            out[y * nw + x] = s // area
    return nw, nh, bytes(out)


def _pil_gray(img) -> tuple[int, int, bytes]:
    img = img.convert("L")
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    return img.width, img.height, img.tobytes()


def from_picture(data: bytes) -> str | None:
    """The code in a picture file's bytes, or None if none is found."""
    if data.startswith(b"\x89PNG"):
        try:
            return qrscan.scan(*shrink(*png_gray(data)))
        except PictureError:
            pass
    try:
        import io

        from PIL import Image  # (the phone builds include Pillow)
    except ImportError:
        raise PictureError("this device can't read that kind of picture: use a screenshot (PNG), "
                           "or paste the text") from None
    try:
        return qrscan.scan(*_pil_gray(Image.open(io.BytesIO(data))))
    except OSError:
        raise PictureError("that isn't a picture this device can read") from None
