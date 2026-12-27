"""Large files and video (design C.X.13): chunks, smaller versions, and
video without the metadata a phone writes into it."""

import os
import struct

import pytest

from coulomb import media
from coulomb.repo import CHUNK, RepoError
from coulomb.sync import fetch_large


def box(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(body), kind) + body


def phone_video() -> bytes:
    where = box(b"\xa9xyz", b"+48.8566+002.3522/")
    moov = box(b"moov", box(b"mvhd", bytes(100)) + box(b"udta", where)
               + box(b"meta", box(b"keys", b"com.apple.quicktime.location.ISO6709"))
               + box(b"trak", box(b"tkhd", bytes(84)) + box(b"udta", box(b"\xa9mod", b"Phone 15"))))
    return box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2mp41") + moov + box(b"mdat", b"frames" * 100)


def test_video_loses_where_it_was_made():
    raw = phone_video()
    out, mime = media.clean_video(raw)
    assert mime == "video/mp4" and len(out) == len(raw)  # (nothing moved: offsets into the media data hold)
    for secret in (b"+48.8566", b"ISO6709", b"Phone 15"):
        assert secret in raw and secret not in out
    assert out.endswith(box(b"mdat", b"frames" * 100)) and out.count(b"free") == 3
    with pytest.raises(media.MediaError):
        media.clean_video(raw[:-10] + b"")  # (cut short: a box runs past the end)
    with pytest.raises(media.MediaError):
        media.clean_video(b"not a video at all")


def el(eid: int, body: bytes, unknown: bool = False) -> bytes:
    """An EBML element: its ID's bytes, an 8-byte size (or unknown), its data."""
    size = b"\x01\xff\xff\xff\xff\xff\xff\xff" if unknown else (1 << 56 | len(body)).to_bytes(8, "big")
    return eid.to_bytes((eid.bit_length() + 7) // 8, "big") + size + body


def webm(live: bool = False) -> bytes:
    """A WebM as a phone (or, `live`, a browser recording: sizes unknown) writes it."""
    header = el(0x1A45DFA3, el(0x4286, b"\x01") + el(0x4282, b"webm") + el(0x4287, b"\x04"))
    info = el(0x1549A966, el(0xBF, b"\x12\x34\x56\x78") + el(0x2AD7B1, b"\x0f\x42\x40") + el(0x4D80, b"Lavf60")
              + el(0x5741, b"Pixel 8 camera") + el(0x4461, b"\x01" * 8) + el(0x7BA9, b"at home"))
    tracks = el(0x1654AE6B, el(0xAE, el(0xD7, b"\x01") + el(0x536E, b"Pixel mic") + el(0x86, b"V_VP9")))
    cluster = el(0x1F43B675, el(0xE7, b"\x00") + el(0xA3, b"frames" * 50), unknown=live)
    tags = el(0x1254C367, el(0x7373, el(0x67C8, el(0x45A3, b"LOCATION") + el(0x4487, b"+48.8566+002.3522/"))))
    return header + el(0x18538067, info + tracks + cluster + cluster + tags, unknown=live)


@pytest.mark.parametrize("live", [False, True])
def test_webm_loses_where_and_on_what_it_was_made(live):
    raw = webm(live)
    assert media.sniff_video(raw[:64]) == "video/webm"
    out, mime = media.clean_video(raw)
    assert mime == "video/webm" and len(out) == len(raw)
    for secret in (b"+48.8566", b"LOCATION", b"Pixel", b"at home", b"Lavf", b"\x01" * 8, b"\x12\x34\x56\x78"):
        assert secret in raw and secret not in out
    assert out.count(b"frames" * 50) == 2 and b"V_VP9" in out and b"webm" in out  # (what plays, kept)
    assert media.clean_video(out) == (out, mime)  # (nothing more to take)
    with pytest.raises(media.MediaError):
        i = raw.index(b"\x18\x53\x80\x67") + 4  # (the Segment's size)
        media.clean_video(raw[:i] + b"\x00" + raw[i + 1:])  # (a length that can't be)
    other = raw.replace(b"webm", b"mkvx", 1)  # (Matroska, but not WebM)
    assert media.sniff_video(other[:64]) is None
    if not live:
        with pytest.raises(media.MediaError):
            media.clean_video(raw[:-10])  # (cut short: an element runs past the end)


def test_a_large_file_in_chunks(world):
    alice = world.identity("alice")
    data = os.urandom(2 * CHUNK + 1000)
    emb = alice.put_large(data)
    assert len(emb["chunks"]) == 3 and emb["size"] == len(data)
    thumb = alice.put_blob(b"\x89PNG\r\n\x1a\n" + b"t" * 50)
    eid = alice.create({"type": "clip@1", "embeds": [{**emb, "mime": "video/mp4",
                                                      "variants": [{"id": thumb, "mime": "image/png", "w": 160, "h": 90}]}]})
    world.build_publish(alice, "alice")
    assert fetch_large(world.fetcher, [world.url("alice")], emb, 64 * 1024 * 1024) == data
    assert fetch_large(world.fetcher, [world.url("alice")], emb, CHUNK) is None  # (more than wanted: not fetched)
    assert alice.put_large(b"small") == {"id": alice.put_blob(b"small")}

    alice.delete(eid)  # (every chunk and version goes with it)
    world.build_publish(alice, "alice")
    world.build_publish(alice, "alice")
    host = world.tmp / "hosts" / "alice"
    assert not any((host / alice.store.obj_path(o)).exists() for o in [*emb["chunks"], thumb])


def test_embeds_are_checked(world):
    alice = world.identity("alice")
    a, b = alice.put_blob(b"a"), alice.put_blob(b"b")
    for bad in ({"id": a, "chunks": [b, a], "size": 2},  # (the first chunk is its id)
                {"id": a, "chunks": [a, b]},  # (no size)
                {"id": a, "variants": [{"id": b, "mime": "image/png"}]},  # (no size of its own)
                {"id": a, "chunks": [a, os.urandom(34)], "size": 2}):  # (not a blob of mine)
        with pytest.raises(RepoError):
            alice.create({"type": "clip@1", "embeds": [bad]})
