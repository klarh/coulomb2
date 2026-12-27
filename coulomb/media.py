"""Uploaded images: what's accepted, and what's removed before an image
becomes a blob in the owner's repository (and so a public file wherever
the site is hosted).

Accepted: PNG, JPEG, GIF and WebP, recognised by their bytes (a claimed
type or file name is never trusted). Not SVG: it can carry script, and a
site's own origin would serve it.

Removed: metadata that says more than the picture shows. Phone photos carry
EXIF with the GPS position, the camera's serial number and the time. JPEG
loses its EXIF/XMP/IPTC segments and comments, except for a fresh, minimal
EXIF that keeps only the orientation (without it a phone photo shows
sideways). PNG loses its text, time and EXIF chunks; WebP its EXIF and
XMP chunks; GIF its comments and XMP. Colour profiles and animation are
kept. Pixels are never decoded or re-encoded: standard library only, so
it runs everywhere the app does.

A malformed file is refused rather than passed through.
"""

from __future__ import annotations

import struct

IMAGE_MAX = 8 * 1024 * 1024  # bytes per image
IMAGES_PER_POST = 4
ARTICLE_IMAGES = 16
ALT_MAX = 1000
MIMES = ("image/png", "image/jpeg", "image/gif", "image/webp")


class MediaError(ValueError):
    pass


def sniff(data: bytes) -> str | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def clean(data: bytes) -> tuple[bytes, str]:
    """(the image without its metadata, its type). Raises MediaError."""
    if not isinstance(data, (bytes, bytearray)):
        raise MediaError("an image is bytes")
    data = bytes(data)
    if len(data) > IMAGE_MAX:
        raise MediaError(f"images can be at most {IMAGE_MAX // (1024 * 1024)} MB")
    mime = sniff(data)
    if mime is None:
        raise MediaError("only PNG, JPEG, GIF and WebP images can be posted")
    try:
        out = {"image/png": _png, "image/jpeg": _jpeg, "image/gif": _gif, "image/webp": _webp}[mime](data)
    except (IndexError, struct.error, ValueError) as e:
        raise MediaError(f"that {mime.split('/')[1].upper()} file is damaged ({e})") from None
    return out, mime


def check_alt(alt) -> str:
    alt = "" if alt is None else str(alt)
    if len(alt) > ALT_MAX:
        raise MediaError(f"image descriptions can be at most {ALT_MAX} characters")
    return alt


def dimensions(data: bytes) -> tuple[int, int] | None:
    """(width, height) as the image is shown (a JPEG's EXIF orientation applied), read from its
    header alone; None when the header doesn't say. Pages reserve the space before the image
    loads, and layouts (a panorama row, a tall tile) are chosen from it."""
    try:
        mime = sniff(data)
        if mime == "image/png" and data[12:16] == b"IHDR":
            w, h = struct.unpack(">II", data[16:24])
        elif mime == "image/gif":
            w, h = struct.unpack("<HH", data[6:10])
        elif mime == "image/webp":
            w, h = _webp_size(data)
        elif mime == "image/jpeg":
            w, h = _jpeg_size(data)
        else:
            return None
    except (IndexError, struct.error, ValueError):
        return None
    return (w, h) if 0 < w <= 1 << 16 and 0 < h <= 1 << 16 else None


def _webp_size(d: bytes) -> tuple[int, int]:
    kind = d[12:16]
    if kind == b"VP8X":
        return 1 + int.from_bytes(d[24:27], "little"), 1 + int.from_bytes(d[27:30], "little")
    if kind == b"VP8L":
        b = int.from_bytes(d[21:25], "little")
        return 1 + (b & 0x3FFF), 1 + ((b >> 14) & 0x3FFF)
    if kind == b"VP8 " and d[23:26] == b"\x9d\x01\x2a":
        w, h = struct.unpack("<HH", d[26:30])
        return w & 0x3FFF, h & 0x3FFF
    raise ValueError("no size")


def _jpeg_size(d: bytes) -> tuple[int, int]:
    i, orient, size = 2, 1, None
    while i + 4 <= len(d):
        if d[i] != 0xFF:
            raise ValueError("expected a marker")
        m = d[i + 1]
        if m == 0xFF:
            i += 1
            continue
        if m in (0x01, *range(0xD0, 0xD8)):
            i += 2
            continue
        if m in (0xD9, 0xDA):
            break
        (n,) = struct.unpack(">H", d[i + 2:i + 4])
        if m == 0xE1:
            orient = max(orient, _orientation(d[i + 4:i + 2 + n]))
        elif m in (*range(0xC0, 0xC4), *range(0xC5, 0xC8), *range(0xC9, 0xCC), *range(0xCD, 0xD0)):
            h, w = struct.unpack(">HH", d[i + 5:i + 9])
            size = (w, h)
        i += 2 + n
    if size is None:
        raise ValueError("no frame header")
    return (size[1], size[0]) if orient >= 5 else size


# --- PNG ----------------------------------------------------------------------------------

PNG_DROP = {b"tEXt", b"zTXt", b"iTXt", b"eXIf", b"tIME"}


def _png(d: bytes) -> bytes:
    out, i = [d[:8]], 8
    while True:
        n, kind = struct.unpack(">I4s", d[i:i + 8])
        end = i + 12 + n
        if end > len(d):
            raise ValueError("truncated chunk")
        if kind not in PNG_DROP:
            out.append(d[i:end])
        i = end
        if kind == b"IEND":
            return b"".join(out)


# --- JPEG ---------------------------------------------------------------------------------

def _orientation(app1: bytes) -> int:
    """EXIF orientation (1-8) from an APP1 payload, or 1."""
    if app1[:6] != b"Exif\0\0":
        return 1
    t = app1[6:]
    bo = {b"II": "<", b"MM": ">"}.get(t[:2])
    if bo is None:
        return 1
    try:
        (ifd,) = struct.unpack(bo + "I", t[4:8])
        (n,) = struct.unpack(bo + "H", t[ifd:ifd + 2])
        for j in range(n):
            tag, typ, _count = struct.unpack(bo + "HHI", t[ifd + 2 + 12 * j:ifd + 10 + 12 * j])
            if tag == 0x0112 and typ == 3:
                (v,) = struct.unpack(bo + "H", t[ifd + 10 + 12 * j:ifd + 12 + 12 * j])
                return v if 1 <= v <= 8 else 1
    except struct.error:
        return 1
    return 1


def _exif_orientation(v: int) -> bytes:
    tiff = b"MM\0*" + struct.pack(">IH", 8, 1) + struct.pack(">HHIHH", 0x0112, 3, 1, v, 0) + struct.pack(">I", 0)
    body = b"Exif\0\0" + tiff
    return b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body


def _jpeg(d: bytes) -> bytes:
    out, i, orient = [], 2, 1
    head = [d[:2]]  # SOI
    while True:
        if d[i] != 0xFF:
            raise ValueError("expected a marker")
        m = d[i + 1]
        if m == 0xFF:  # fill byte
            i += 1
            continue
        if m in (0x01, *range(0xD0, 0xD8)):  # no length
            out.append(d[i:i + 2])
            i += 2
            continue
        if m == 0xD9:
            out.append(d[i:i + 2])
            break
        (n,) = struct.unpack(">H", d[i + 2:i + 4])
        if n < 2 or i + 2 + n > len(d):
            raise ValueError("truncated segment")
        seg, payload = d[i:i + 2 + n], d[i + 4:i + 2 + n]
        i += 2 + n
        if m == 0xDA:  # start of scan: entropy-coded data and everything after, verbatim
            out.append(seg + d[i:])
            break
        if m == 0xE1:
            orient = max(orient, _orientation(payload))
            continue
        if m == 0xFE or (0xE3 <= m <= 0xEF and m != 0xEE) or (m == 0xE2 and not payload.startswith(b"ICC_PROFILE")):
            continue  # comments, IPTC/Photoshop (APP13), vendor segments
        if m == 0xE0 and not out:
            head.append(seg)  # JFIF/JFXX first
            continue
        out.append(seg)
    if orient != 1:
        head.append(_exif_orientation(orient))
    return b"".join(head + out)


# --- WebP ---------------------------------------------------------------------------------

def _webp(d: bytes) -> bytes:
    (size,) = struct.unpack("<I", d[4:8])
    if size + 8 > len(d) or size < 4:
        raise ValueError("truncated file")
    chunks, i, end = [], 12, 8 + size
    while i < end:
        kind, n = d[i:i + 4], struct.unpack("<I", d[i + 4:i + 8])[0]
        stop = i + 8 + n + (n & 1)
        if i + 8 + n > end:
            raise ValueError("truncated chunk")
        if kind not in (b"EXIF", b"XMP "):
            c = d[i:stop]
            if kind == b"VP8X":
                c = c[:8] + bytes([c[8] & ~0x0C]) + c[9:]  # clear the EXIF and XMP flags
            chunks.append(c)
        i = stop
    body = b"WEBP" + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body


# --- GIF ----------------------------------------------------------------------------------

def _sub_blocks(d: bytes, i: int) -> int:
    """Index just past a run of data sub-blocks starting at i."""
    while True:
        n = d[i]
        i += 1 + n
        if n == 0:
            if i > len(d):
                raise ValueError("truncated block")
            return i


def _gif(d: bytes) -> bytes:
    flags = d[10]
    i = 13 + (3 * (2 << (flags & 7)) if flags & 0x80 else 0)
    out = [d[:i]]
    while True:
        b = d[i]
        if b == 0x3B:
            out.append(b"\x3b")
            return b"".join(out)
        if b == 0x2C:  # image: descriptor, local colour table, LZW size, data
            f = d[i + 9]
            j = i + 10 + (3 * (2 << (f & 7)) if f & 0x80 else 0) + 1
            j = _sub_blocks(d, j)
            out.append(d[i:j])
        elif b == 0x21:
            label = d[i + 1]
            j = _sub_blocks(d, i + 2)
            app = d[i + 3:i + 14] if label == 0xFF else b""
            if label != 0xFE and app != b"XMP DataXMP":
                out.append(d[i:j])
        else:
            raise ValueError("unknown block")
        i = j


# --- video (MP4, QuickTime, WebM) -------------------------------------------------------------

VIDEO_MAX = 256 * 1024 * 1024
VIDEO_MIMES = ("video/mp4", "video/quicktime", "video/webm")
_CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"dinf", b"moof", b"traf"}
_DROP = {b"udta", b"meta"}  # (user data and metadata: where a phone writes its position, the device, the time)
_XMP = bytes.fromhex("be7acfcb97a942e89c71999491e3afac")


def sniff_video(data: bytes) -> str | None:
    """A video's type from its first bytes (64 are enough for WebM's DocType), or None."""
    if data[:4] == _EBML:
        return "video/webm" if _doctype(bytes(data[:64])) == b"webm" else None  # (not other Matroska)
    if data[4:8] != b"ftyp":
        return None
    return "video/quicktime" if data[8:12] == b"qt  " else "video/mp4"


def clean_video(data: bytes) -> tuple[bytes, str]:
    """(the video without its metadata, its type). Raises MediaError.

    MP4 and QuickTime keep a phone's position, model and times in "udta" and
    "meta" boxes (and XMP in a "uuid" box). Each is turned into a "free" box
    of the same size, its bytes zeroed: nothing moves, so the offsets into
    the media data stay right. WebM keeps them in Tags and Attachments, and
    the segment's date: each becomes a Void element of the same size; the
    title, the apps that wrote it and the tracks' names are zeroed in place
    (a string may end in zeros). Frames are never decoded."""
    if not isinstance(data, (bytes, bytearray)):
        raise MediaError("a video is bytes")
    if len(data) > VIDEO_MAX:
        raise MediaError(f"videos can be at most {VIDEO_MAX // (1024 * 1024)} MB")
    mime = sniff_video(bytes(data[:64]))
    if mime is None:
        raise MediaError("only MP4, QuickTime and WebM videos can be posted")
    out = bytearray(data)
    try:
        if mime == "video/webm":
            _ebml(out, 0, len(out), 0)
        else:
            _boxes(out, 0, len(out), 0)
    except (IndexError, struct.error, ValueError) as e:
        raise MediaError(f"that video file is damaged ({e})") from None
    return bytes(out), mime


def _boxes(d: bytearray, i: int, end: int, depth: int):
    if depth > 8:
        raise ValueError("boxes nested too deep")
    while i < end:
        if end - i < 8:
            raise ValueError("a box is cut short")
        size, kind = struct.unpack(">I4s", d[i:i + 8])
        head = 8
        if size == 1:
            size, head = struct.unpack(">Q", d[i + 8:i + 16])[0], 16
        elif size == 0:
            size = end - i
        if size < head or i + size > end:
            raise ValueError("a box's size is wrong")
        if kind in _DROP or (kind == b"uuid" and bytes(d[i + head:i + head + 16]) == _XMP):
            d[i + 4:i + 8] = b"free"
            d[i + head:i + size] = bytes(size - head)
        elif kind in _CONTAINERS:
            _boxes(d, i + head, i + size, depth + 1)
        i += size


# (WebM is Matroska: EBML elements, each an ID, a size and its data, the sizes variable-length)
_EBML = b"\x1a\x45\xdf\xa3"
_SEGMENT, _CLUSTER = 0x18538067, 0x1F43B675
_WEBM_DESCEND = {_SEGMENT, 0x1549A966, 0x1654AE6B, 0xAE}  # (Segment, Info, Tracks, a TrackEntry)
_WEBM_VOID = {0x1254C367, 0x1941A469, 0x4461, 0xBF}  # (Tags, Attachments, DateUTC; a CRC-32, wrong once zeroed)
_WEBM_ZERO = {0x7BA9, 0x4D80, 0x5741, 0x536E}  # (Title, MuxingApp, WritingApp, a track's Name)
_WEBM_TOP = {0x114D9B74, 0x1549A966, 0x1654AE6B, _CLUSTER, 0x1C53BB6B, 0x1043A770, 0x1254C367, 0x1941A469}
_UNKNOWN = object()


def _vint(d, i: int, keep_marker: bool):
    """(value, width) of the variable-length integer at d[i]; a size of all ones is unknown."""
    first = d[i]
    if first == 0:
        raise ValueError("a length is wrong")
    w = 8 - first.bit_length() + 1
    if i + w > len(d):
        raise ValueError("an element is cut short")
    v = int.from_bytes(d[i:i + w], "big")
    if keep_marker:
        return v, w
    v &= (1 << (7 * w)) - 1
    return (_UNKNOWN if v == (1 << (7 * w)) - 1 else v), w


def _void(d: bytearray, i: int, end: int):
    """Make d[i:end] one Void element (ID 0xEC), its data zeroed."""
    n = end - i
    w = 8 if n - 1 >= 9 else n - 1  # (a size of `w` bytes, the rest data)
    if w < 1:
        raise ValueError("an element is too small to remove")
    data = n - 1 - w
    d[i] = 0xEC
    d[i + 1:i + 1 + w] = ((1 << (7 * w)) | data).to_bytes(w, "big")
    d[i + 1 + w:end] = bytes(data)


def _ebml(d: bytearray, i: int, end: int, depth: int, until_top: bool = False) -> int:
    """Walk elements in d[i:end], removing metadata; returns where the walk stopped (an element of
    unknown size ends where a sibling of its parent begins)."""
    if depth > 8:
        raise ValueError("elements nested too deep")
    while i < end:
        eid, iw = _vint(d, i, True)
        if until_top and eid in _WEBM_TOP:
            return i
        size, sw = _vint(d, i + iw, False)
        start = i + iw + sw
        if size is _UNKNOWN:  # (a live recording's Segment or Cluster: it runs to what comes after it)
            if eid == _SEGMENT:
                i = _ebml(d, start, end, depth + 1)
            elif eid == _CLUSTER:
                i = _ebml(d, start, end, depth + 1, until_top=True)
            else:
                raise ValueError("an element of unknown size")
            continue
        stop = start + size
        if stop > end:
            raise ValueError("an element's size is wrong")
        if eid in _WEBM_VOID:
            _void(d, i, stop)
        elif eid in _WEBM_ZERO:
            d[start:stop] = bytes(size)
        elif eid in _WEBM_DESCEND or (depth == 0 and eid == 0x1A45DFA3):
            _ebml(d, start, stop, depth + 1)
        i = stop
    return i


def _doctype(d: bytes) -> bytes | None:
    """The DocType in the EBML header at the start of `d`, or None."""
    try:
        _, iw = _vint(d, 0, True)
        size, sw = _vint(d, iw, False)
        i = iw + sw
        end = min(len(d), i + size) if size is not _UNKNOWN else len(d)
        while i < end:
            eid, iw = _vint(d, i, True)
            n, sw = _vint(d, i + iw, False)
            if n is _UNKNOWN:
                return None
            if eid == 0x4282:
                return d[i + iw + sw:i + iw + sw + n].rstrip(b"\0")
            i += iw + sw + n
    except (ValueError, IndexError):
        return None
    return None

