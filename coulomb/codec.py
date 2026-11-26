"""Restricted deterministic CBOR (design §II.2).

Supported values: int (int64 range), bytes, str, list/tuple, dict with str keys,
bool, None. Encoding is RFC 8949 core deterministic; decoding *rejects* anything
that is not exactly the canonical encoding.
"""

from __future__ import annotations

import struct

INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1
MAX_DEPTH = 32
DEFAULT_MAX_SIZE = 64 * 1024 * 1024


class CodecError(ValueError):
    pass


def _head(major: int, n: int) -> bytes:
    if n < 24:
        return bytes([(major << 5) | n])
    if n < 0x100:
        return bytes([(major << 5) | 24, n])
    if n < 0x10000:
        return bytes([(major << 5) | 25]) + struct.pack(">H", n)
    if n < 0x100000000:
        return bytes([(major << 5) | 26]) + struct.pack(">I", n)
    return bytes([(major << 5) | 27]) + struct.pack(">Q", n)


def encode(value) -> bytes:
    out = bytearray()
    _enc(value, out, 0)
    return bytes(out)


def _enc(v, out: bytearray, depth: int) -> None:
    if depth > MAX_DEPTH:
        raise CodecError("nesting too deep")
    if v is None:
        out.append(0xF6)
    elif v is True:
        out.append(0xF5)
    elif v is False:
        out.append(0xF4)
    elif isinstance(v, int):
        if not INT64_MIN <= v <= INT64_MAX:
            raise CodecError("integer outside int64 range")
        out += _head(0, v) if v >= 0 else _head(1, -1 - v)
    elif isinstance(v, (bytes, bytearray, memoryview)):
        b = bytes(v)
        out += _head(2, len(b))
        out += b
    elif isinstance(v, str):
        b = v.encode("utf-8")
        out += _head(3, len(b))
        out += b
    elif isinstance(v, (list, tuple)):
        out += _head(4, len(v))
        for item in v:
            _enc(item, out, depth + 1)
    elif isinstance(v, dict):
        items = []
        for k, val in v.items():
            if not isinstance(k, str):
                raise CodecError("map keys must be text")
            items.append((encode(k), val))
        items.sort(key=lambda kv: kv[0])
        out += _head(5, len(items))
        for kb, val in items:
            out += kb
            _enc(val, out, depth + 1)
    else:
        raise CodecError(f"unsupported type {type(v).__name__}")


def decode(data: bytes, max_size: int = DEFAULT_MAX_SIZE):
    data = bytes(data)
    if len(data) > max_size:
        raise CodecError("input exceeds size limit")
    d = _Decoder(data)
    value = d.item(0)
    if d.pos != len(data):
        raise CodecError("trailing bytes")
    return value


class _Decoder:
    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def _take(self, n: int) -> bytes:
        if n > len(self.data) - self.pos:
            raise CodecError("truncated input")
        b = self.data[self.pos : self.pos + n]
        self.pos += n
        return b

    def _arg(self, info: int) -> int:
        if info < 24:
            return info
        if info == 24:
            n = self._take(1)[0]
            if n < 24:
                raise CodecError("non-shortest integer/length")
            return n
        if info == 25:
            n = struct.unpack(">H", self._take(2))[0]
            if n < 0x100:
                raise CodecError("non-shortest integer/length")
            return n
        if info == 26:
            n = struct.unpack(">I", self._take(4))[0]
            if n < 0x10000:
                raise CodecError("non-shortest integer/length")
            return n
        if info == 27:
            n = struct.unpack(">Q", self._take(8))[0]
            if n < 0x100000000:
                raise CodecError("non-shortest integer/length")
            return n
        if info == 31:
            raise CodecError("indefinite length not allowed")
        raise CodecError("reserved additional info")

    def item(self, depth: int):
        if depth > MAX_DEPTH:
            raise CodecError("nesting too deep")
        ib = self._take(1)[0]
        major, info = ib >> 5, ib & 0x1F
        if major == 7:
            if info == 20:
                return False
            if info == 21:
                return True
            if info == 22:
                return None
            raise CodecError("unsupported simple value or float")
        if major == 6:
            raise CodecError("tags not allowed")
        n = self._arg(info)
        if major == 0:
            if n > INT64_MAX:
                raise CodecError("integer outside int64 range")
            return n
        if major == 1:
            if n > INT64_MAX:
                raise CodecError("integer outside int64 range")
            return -1 - n
        if major == 2:
            return self._take(n)
        if major == 3:
            try:
                return self._take(n).decode("utf-8")
            except UnicodeDecodeError as e:
                raise CodecError("invalid UTF-8") from e
        if major == 4:
            if n > len(self.data) - self.pos:
                raise CodecError("truncated input")
            return [self.item(depth + 1) for _ in range(n)]
        # major == 5
        if 2 * n > len(self.data) - self.pos:
            raise CodecError("truncated input")
        out = {}
        prev = None
        for _ in range(n):
            start = self.pos
            if start >= len(self.data) or self.data[start] >> 5 != 3:
                raise CodecError("map keys must be text")
            k = self.item(depth + 1)
            kb = self.data[start : self.pos]
            if prev is not None and kb <= prev:
                raise CodecError("map keys unsorted or duplicated")
            prev = kb
            out[k] = self.item(depth + 1)
        return out
