"""Adding a device with one code (design C.D, "Adding a device with one code").

The device you already have makes an add-device code: the identity, its
site address, the home destination (with what it needs to publish there),
and a one-time pairing key. The new device, given the code, joins and sends
its device request back sealed with the pairing key: through the identity's
own inbox when it has one (anyone may submit; only the identity's devices
read it), else shown for pasting. The existing device opens it, shows the
new device's label and check words (the same words show on the new device),
and grants it when you confirm. An admin certificate, if asked for, goes
back the same way.

The code carries credentials (a GitHub token, an S3 secret): it's shown once,
and treated like a password. Without approval on the existing device it
grants nothing; the pairing key expires after PAIRING_TTL_MS.
"""

from __future__ import annotations

import hashlib
import os

from . import chacha
from .codec import decode, encode
from .crypto import CryptoError
from .hpke import hkdf
from .ids import b32, unb32

PREFIX = "coulomb-device:"
MAGIC = b"coulomb-pair/v1"
PAIRING_TTL_MS = 60 * 60 * 1000


def make_code(iid: bytes, location: str, destinations: list[dict], key: bytes) -> str:
    return PREFIX + b32(encode({"i": iid, "l": location, "d": destinations, "k": key}))


def parse_code(text: str) -> dict:
    """{"iid", "location", "destinations", "key"}."""
    t = "".join(text.split()).lower()  # (a QR code carries it in capitals: a smaller code)
    if not t.startswith(PREFIX):
        raise ValueError("that isn't an add-device code (it starts with coulomb-device:)")
    try:
        d = decode(unb32(t[len(PREFIX):]))
        out = {"iid": d["i"], "location": d["l"], "destinations": list(d["d"]), "key": d["k"]}
    except (ValueError, KeyError, TypeError):
        raise ValueError("that code is damaged (copy all of it)") from None
    if not (isinstance(out["iid"], bytes) and isinstance(out["location"], str) and isinstance(out["key"], bytes)
            and len(out["key"]) == 32 and all(isinstance(x, dict) for x in out["destinations"])):
        raise ValueError("that code is damaged (copy all of it)")
    return out


def kid(key: bytes) -> bytes:
    return hashlib.sha256(b"coulomb-pair-id" + key).digest()[:8]


def seal(key: bytes, msg: dict) -> bytes:
    """An inbox item for the other side of the pairing."""
    k, n = kid(key), os.urandom(12)
    return MAGIC + k + n + chacha.seal(hkdf(key, b"coulomb-pair/v1"), n, encode(msg), MAGIC + k)


def is_item(data) -> bool:
    return isinstance(data, bytes) and data.startswith(MAGIC)


def open_item(keys: list[bytes], data: bytes) -> tuple[bytes, dict] | None:
    """(the key it was sealed with, the message), or None (not ours)."""
    if not is_item(data) or len(data) < len(MAGIC) + 20:
        return None
    k, n, ct = data[len(MAGIC):len(MAGIC) + 8], data[len(MAGIC) + 8:len(MAGIC) + 20], data[len(MAGIC) + 20:]
    for key in keys:
        if kid(key) != k:
            continue
        try:
            msg = decode(chacha.open(hkdf(key, b"coulomb-pair/v1"), n, ct, MAGIC + k))
        except (CryptoError, ValueError):
            return None
        return (key, msg) if isinstance(msg, dict) else None
    return None


def check_words(request: bytes) -> str:
    """What both devices show for a device request: if they match, the
    request you're granting is the one the new device made."""
    t = b32(hashlib.sha256(b"coulomb-pair-check" + request).digest())
    return "-".join(t[i:i + 4] for i in range(0, 12, 4))


# The emoji table of Matrix's short authentication strings (64 pictures
# chosen to be told apart at a glance, each with a name to read aloud).
EMOJI = [
    ("🐶", "Dog"), ("🐱", "Cat"), ("🦁", "Lion"), ("🐎", "Horse"), ("🦄", "Unicorn"), ("🐷", "Pig"),
    ("🐘", "Elephant"), ("🐰", "Rabbit"), ("🐼", "Panda"), ("🐓", "Rooster"), ("🐧", "Penguin"),
    ("🐢", "Turtle"), ("🐟", "Fish"), ("🐙", "Octopus"), ("🦋", "Butterfly"), ("🌷", "Flower"),
    ("🌳", "Tree"), ("🌵", "Cactus"), ("🍄", "Mushroom"), ("🌏", "Globe"), ("🌙", "Moon"), ("☁️", "Cloud"),
    ("🔥", "Fire"), ("🍌", "Banana"), ("🍎", "Apple"), ("🍓", "Strawberry"), ("🌽", "Corn"), ("🍕", "Pizza"),
    ("🎂", "Cake"), ("❤️", "Heart"), ("😀", "Smiley"), ("🤖", "Robot"), ("🎩", "Hat"), ("👓", "Glasses"),
    ("🔧", "Spanner"), ("🎅", "Santa"), ("👍", "Thumbs up"), ("☂️", "Umbrella"), ("⌛", "Hourglass"),
    ("⏰", "Clock"), ("🎁", "Gift"), ("💡", "Light bulb"), ("📕", "Book"), ("✏️", "Pencil"),
    ("📎", "Paperclip"), ("✂️", "Scissors"), ("🔒", "Lock"), ("🔑", "Key"), ("🔨", "Hammer"),
    ("☎️", "Telephone"), ("🏁", "Flag"), ("🚂", "Train"), ("🚲", "Bicycle"), ("✈️", "Aeroplane"),
    ("🚀", "Rocket"), ("🏆", "Trophy"), ("⚽", "Ball"), ("🎸", "Guitar"), ("🎺", "Trumpet"), ("🔔", "Bell"),
    ("⚓", "Anchor"), ("🎧", "Headphones"), ("📁", "Folder"), ("📌", "Pin"),
]
EMOJI_COUNT = 7  # 42 bits


def check_emoji(request: bytes) -> list[list[str]]:
    """The same check as `check_words`, as [[emoji, name], …]: an
    alternative some find easier to compare across two screens."""
    n = int.from_bytes(hashlib.sha256(b"coulomb-pair-emoji" + request).digest()[:8], "big")
    return [list(EMOJI[(n >> (58 - 6 * i)) & 63]) for i in range(EMOJI_COUNT)]
