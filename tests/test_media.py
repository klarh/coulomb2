"""Uploaded images (microblog.media): recognised by their bytes, metadata
removed (EXIF with GPS, text chunks, comments, XMP) while orientation,
colour profiles and pixels stay; SVG, damaged and oversized files refused."""

import struct
import zlib

import pytest

from microblog import media
from microblog.media import MediaError


def png(extra_chunks=()):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x00\x00")
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + b"".join(chunk(k, v) for k, v in extra_chunks)
            + chunk(b"IDAT", idat) + chunk(b"IEND", b""))


def exif(orientation=6, gps=True):
    entries = [(0x0112, 3, 1, struct.pack(">HH", orientation, 0))]
    if gps:
        entries.append((0x8825, 4, 1, struct.pack(">I", 100)))  # GPS IFD pointer
    ifd = struct.pack(">H", len(entries)) + b"".join(struct.pack(">HHI", t, ty, c) + v for t, ty, c, v in entries)
    tiff = b"MM\0*" + struct.pack(">I", 8) + ifd + struct.pack(">I", 0) + b"GPS 51.5N 0.12W serial 1234"
    return b"Exif\0\0" + tiff


def seg(marker, payload):
    return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def jpeg(orientation=6):
    return (b"\xff\xd8" + seg(0xE0, b"JFIF\0\x01\x01\0\0\x01\0\x01\0\0") + seg(0xE1, exif(orientation))
            + seg(0xE1, b"http://ns.adobe.com/xap/1.0/\0<x:xmpmeta>secret</x:xmpmeta>")
            + seg(0xE2, b"ICC_PROFILE\0\x01\x01profile") + seg(0xED, b"Photoshop 3.0\0IPTC caption")
            + seg(0xFE, b"a comment") + seg(0xDB, b"\0" + bytes(64))
            + seg(0xDA, b"\x01\x01\0\0\x3f\0") + b"\x12\x34\xff\x00\x56" + b"\xff\xd9")


def test_png_loses_text_and_time():
    data = png([(b"tEXt", b"Author\0me at home"), (b"iCCP", b"icc\0\0x"), (b"tIME", bytes(7)),
                (b"eXIf", exif()[6:])])
    out, mime = media.clean(data)
    assert mime == "image/png" and b"me at home" not in out and b"tIME" not in out and b"GPS" not in out
    assert b"iCCP" in out and out == png([(b"iCCP", b"icc\0\0x")])


def test_jpeg_keeps_only_orientation():
    out, mime = media.clean(jpeg(6))
    assert mime == "image/jpeg"
    for gone in (b"GPS", b"serial", b"xmpmeta", b"IPTC", b"a comment"):
        assert gone not in out
    assert b"ICC_PROFILE" in out and out.endswith(b"\x12\x34\xff\x00\x56\xff\xd9")
    assert out.startswith(b"\xff\xd8\xff\xe0")  # JFIF still first
    app1 = out.index(b"\xff\xe1")
    assert media._orientation(out[app1 + 4:app1 + 4 + struct.unpack(">H", out[app1 + 2:app1 + 4])[0] - 2]) == 6
    assert b"\xff\xe1" not in media.clean(jpeg(1))[0]  # upright: no EXIF at all


def test_webp_and_gif():
    vp8x = b"VP8X" + struct.pack("<I", 10) + bytes([0x0C | 0x10]) + bytes(9)
    body = vp8x + b"VP8L" + struct.pack("<I", 5) + b"\x2f\0\0\0\0\0" + b"EXIF" + struct.pack("<I", 4) + b"GPS!" \
        + b"XMP " + struct.pack("<I", 3) + b"xmp\0"
    webp = b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body
    out, mime = media.clean(webp)
    assert mime == "image/webp" and b"GPS!" not in out and b"xmp" not in out
    assert out[20] == 0x10 and struct.unpack("<I", out[4:8])[0] == len(out) - 8

    gif = (b"GIF89a" + struct.pack("<HHBBB", 1, 1, 0x80, 0, 0) + bytes(6)  # 2-colour table
           + b"\x21\xfe\x09my secret\x00"  # comment
           + b"\x21\xff\x0bXMP DataXMP\x03abc\x00"
           + b"\x21\xf9\x04\x00\x00\x00\x00\x00"  # graphic control: kept
           + b"\x2c" + bytes(4) + struct.pack("<HH", 1, 1) + b"\x00" + b"\x02\x02\x44\x01\x00" + b"\x3b")
    out, mime = media.clean(gif)
    assert mime == "image/gif" and b"my secret" not in out and b"XMP" not in out and b"\x21\xf9" in out


def test_refused():
    for bad in (b"<svg onload=alert(1)>", b"GIF89a", b"\x89PNG\r\n\x1a\n\0\0\0\x0dIHDR", b"hello"):
        with pytest.raises(MediaError):
            media.clean(bad)
    with pytest.raises(MediaError, match="at most"):
        media.clean(b"\x89PNG\r\n\x1a\n" + bytes(media.IMAGE_MAX))
    with pytest.raises(MediaError):
        media.check_alt("x" * (media.ALT_MAX + 1))
