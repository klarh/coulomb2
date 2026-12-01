"""QR codes, in pure Python (no dependencies: phones and browsers too).

    matrix = encode("COULOMB-DEVICE:…")   # [[bool]], True is dark
    data = png(matrix, scale=6)           # a PNG to show

Model 2 QR, error correction level M, versions 1-40, byte or alphanumeric
mode (alphanumeric when every character allows it: uppercase text makes a
smaller code), the mask with the lowest penalty. Follows ISO/IEC 18004, as
in Project Nayuki's reference implementation.
"""

from __future__ import annotations

import struct
import zlib

ALNUM = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:"

# level M, index = version (ISO/IEC 18004 table 9)
ECC_PER_BLOCK = [-1, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26, 26, 28, 28, 28,
                 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28]
BLOCKS = [-1, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16, 17, 17, 18, 20, 21, 23, 25, 26, 28, 29,
          31, 33, 35, 37, 38, 40, 43, 45, 47, 49]
FORMAT_M = 0  # the format-information bits of level M

# Every level, for reading codes others made: {format bits: (ecc codewords per block, blocks)}, by version.
LEVELS = {
    1: ("L", [-1, 7, 10, 15, 20, 26, 18, 20, 24, 30, 18, 20, 24, 26, 30, 22, 24, 28, 30, 28, 28, 28, 28, 30, 30, 26,
              28, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30],
         [-1, 1, 1, 1, 1, 1, 2, 2, 2, 2, 4, 4, 4, 4, 4, 6, 6, 6, 6, 7, 8, 8, 9, 9, 10, 12, 12, 12, 13, 14, 15, 16, 17,
          18, 19, 19, 20, 21, 22, 24, 25]),
    0: ("M", ECC_PER_BLOCK, BLOCKS),
    3: ("Q", [-1, 13, 22, 18, 26, 18, 24, 18, 22, 20, 24, 28, 26, 24, 20, 30, 24, 28, 28, 26, 30, 28, 30, 30, 30, 30,
              28, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30],
         [-1, 1, 1, 2, 2, 4, 4, 6, 6, 8, 8, 8, 10, 12, 16, 12, 17, 16, 18, 21, 20, 23, 23, 25, 27, 29, 34, 34, 35, 38,
          40, 43, 45, 48, 51, 53, 56, 59, 62, 65, 68]),
    2: ("H", [-1, 17, 28, 22, 16, 22, 28, 26, 26, 24, 28, 24, 28, 22, 24, 24, 30, 28, 28, 26, 28, 30, 24, 30, 30, 30,
              30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30],
         [-1, 1, 1, 2, 4, 4, 4, 5, 6, 8, 8, 11, 11, 16, 16, 18, 16, 19, 21, 25, 25, 25, 34, 30, 32, 35, 37, 40, 42, 45,
          48, 51, 54, 57, 60, 63, 66, 70, 74, 77, 81]),
}


class QRError(ValueError):
    pass


def _raw_modules(ver: int) -> int:
    n = (16 * ver + 128) * ver + 64
    if ver >= 2:
        align = ver // 7 + 2
        n -= (25 * align - 10) * align - 55
        if ver >= 7:
            n -= 36
    return n


def _data_codewords(ver: int) -> int:
    return _raw_modules(ver) // 8 - ECC_PER_BLOCK[ver] * BLOCKS[ver]


def _gf_mul(x: int, y: int) -> int:
    z = 0
    for i in reversed(range(8)):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z


def _rs_divisor(degree: int) -> list[int]:
    out, root = [0] * (degree - 1) + [1], 1
    for _ in range(degree):
        for j in range(degree):
            out[j] = _gf_mul(out[j], root)
            if j + 1 < degree:
                out[j] ^= out[j + 1]
        root = _gf_mul(root, 2)
    return out


def _rs_remainder(data: list[int], divisor: list[int]) -> list[int]:
    out = [0] * len(divisor)
    for b in data:
        factor = b ^ out.pop(0)
        out.append(0)
        for i, coef in enumerate(divisor):
            out[i] ^= _gf_mul(coef, factor)
    return out


def _bits(text: str) -> tuple[list[int], str]:
    """(the data bits without the length field, mode)."""
    bits: list[int] = []

    def put(value: int, n: int):
        bits.extend((value >> i) & 1 for i in reversed(range(n)))

    if all(c in ALNUM for c in text):
        for i in range(0, len(text) - 1, 2):
            put(ALNUM.index(text[i]) * 45 + ALNUM.index(text[i + 1]), 11)
        if len(text) % 2:
            put(ALNUM.index(text[-1]), 6)
        return bits, "alnum"
    for b in text.encode():
        put(b, 8)
    return bits, "byte"


def _count_bits(mode: str, ver: int) -> int:
    if mode == "alnum":
        return 9 if ver <= 9 else 11 if ver <= 26 else 13
    return 8 if ver <= 9 else 16


def _codewords(text: str) -> tuple[int, list[int]]:
    """(version, the data codewords, padded)."""
    payload, mode = _bits(text)
    n = len(text) if mode == "alnum" else len(text.encode())
    for ver in range(1, 41):
        cb = _count_bits(mode, ver)
        cap = _data_codewords(ver) * 8
        if n < (1 << cb) and 4 + cb + len(payload) <= cap:
            break
    else:
        raise QRError("too much text for a QR code")
    bits: list[int] = []
    for value, width in ((0b0010 if mode == "alnum" else 0b0100, 4), (n, cb)):
        bits.extend((value >> i) & 1 for i in reversed(range(width)))
    bits += payload
    bits += [0] * min(4, cap - len(bits))
    bits += [0] * (-len(bits) % 8)
    out = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = 0xEC
    while len(out) < cap // 8:
        out.append(pad)
        pad ^= 0xEC ^ 0x11
    return ver, out


def _interleave(ver: int, data: list[int]) -> list[int]:
    nblocks, ecc_len = BLOCKS[ver], ECC_PER_BLOCK[ver]
    raw = _raw_modules(ver) // 8
    short = nblocks - raw % nblocks
    short_len = raw // nblocks
    div = _rs_divisor(ecc_len)
    blocks, k = [], 0
    for i in range(nblocks):
        dat = data[k:k + short_len - ecc_len + (0 if i < short else 1)]
        k += len(dat)
        ecc = _rs_remainder(dat, div)
        if i < short:
            dat = [*dat, 0]
        blocks.append(dat + ecc)
    out = []
    for i in range(len(blocks[0])):
        for j, blk in enumerate(blocks):
            if i != short_len - ecc_len or j >= short:
                out.append(blk[i])
    return out


MASKS = [lambda x, y: (x + y) % 2 == 0, lambda x, y: y % 2 == 0, lambda x, y: x % 3 == 0,
         lambda x, y: (x + y) % 3 == 0, lambda x, y: (x // 3 + y // 2) % 2 == 0,
         lambda x, y: x * y % 2 + x * y % 3 == 0, lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
         lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0]


def format_word(level_bits: int, mask: int) -> int:
    """The 15 format bits as placed (BCH-coded, masked)."""
    data = level_bits << 3 | mask
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return (data << 10 | rem) ^ 0x5412


class _Grid:
    def __init__(self, ver: int):
        self.ver, self.size = ver, ver * 4 + 17
        self.m = [[False] * self.size for _ in range(self.size)]
        self.fn = [[False] * self.size for _ in range(self.size)]

    def set(self, x: int, y: int, dark: bool):
        self.m[y][x] = dark
        self.fn[y][x] = True

    def function_patterns(self):
        n = self.size
        for i in range(n):
            self.set(6, i, i % 2 == 0)
            self.set(i, 6, i % 2 == 0)
        for cx, cy in ((3, 3), (n - 4, 3), (3, n - 4)):
            for dy in range(-4, 5):
                for dx in range(-4, 5):
                    x, y = cx + dx, cy + dy
                    if 0 <= x < n and 0 <= y < n:
                        self.set(x, y, max(abs(dx), abs(dy)) not in (2, 4))
        pos = self.alignment_positions()
        last = len(pos) - 1
        for i, a in enumerate(pos):
            for j, b in enumerate(pos):
                if (i, j) in ((0, 0), (0, last), (last, 0)):
                    continue
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        self.set(a + dx, b + dy, max(abs(dx), abs(dy)) != 1)
        self.format_bits(0)
        if self.ver >= 7:
            rem = self.ver
            for _ in range(12):
                rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
            bits = self.ver << 12 | rem
            for i in range(18):
                dark = (bits >> i) & 1 == 1
                a, b = n - 11 + i % 3, i // 3
                self.set(a, b, dark)
                self.set(b, a, dark)

    def alignment_positions(self) -> list[int]:
        if self.ver == 1:
            return []
        align = self.ver // 7 + 2
        step = (self.ver * 8 + align * 3 + 5) // (align * 4 - 4) * 2
        return list(reversed([self.size - 7 - i * step for i in range(align - 1)] + [6]))

    def format_bits(self, mask: int):
        bits = format_word(FORMAT_M, mask)
        n = self.size

        def bit(i):
            return (bits >> i) & 1 == 1

        for i in range(6):
            self.set(8, i, bit(i))
        self.set(8, 7, bit(6))
        self.set(8, 8, bit(7))
        self.set(7, 8, bit(8))
        for i in range(9, 15):
            self.set(14 - i, 8, bit(i))
        for i in range(8):
            self.set(n - 1 - i, 8, bit(i))
        for i in range(8, 15):
            self.set(8, n - 15 + i, bit(i))
        self.set(8, n - 8, True)

    def place(self, codewords: list[int]):
        n, i, total = self.size, 0, len(codewords) * 8
        for right in range(n - 1, 0, -2):
            if right <= 6:
                right -= 1
            for vert in range(n):
                for j in range(2):
                    x = right - j
                    y = n - 1 - vert if (right + 1) & 2 == 0 else vert
                    if not self.fn[y][x] and i < total:
                        self.m[y][x] = (codewords[i >> 3] >> (7 - (i & 7))) & 1 == 1
                        i += 1

    def apply_mask(self, mask: int):
        test = MASKS[mask]
        for y in range(self.size):
            for x in range(self.size):
                if not self.fn[y][x] and test(x, y):
                    self.m[y][x] = not self.m[y][x]

    def penalty(self) -> int:
        n, m, score = self.size, self.m, 0

        def add(history, run):
            if history[0] == 0:
                run += n
            history.pop()
            history.insert(0, run)

        def count(history):
            k = history[1]
            core = k > 0 and history[2] == history[4] == history[5] == k and history[3] == k * 3
            return int(core and history[0] >= k * 4 and history[6] >= k) + int(core and history[6] >= k * 4
                                                                                and history[0] >= k)

        def lines():
            yield from m
            for x in range(n):
                yield [m[y][x] for y in range(n)]

        for line in lines():
            color, run, history = False, 0, [0] * 7
            for v in line:
                if v == color:
                    run += 1
                    if run == 5:
                        score += 3
                    elif run > 5:
                        score += 1
                else:
                    add(history, run)
                    if not color:
                        score += count(history) * 40
                    color, run = v, 1
            if color:
                add(history, run)
                run = 0
            add(history, run + n)
            score += count(history) * 40
        for y in range(n - 1):
            for x in range(n - 1):
                if m[y][x] == m[y][x + 1] == m[y + 1][x] == m[y + 1][x + 1]:
                    score += 3
        dark = sum(map(sum, m))
        total = n * n
        score += ((abs(dark * 20 - total * 10) + total - 1) // total - 1) * 10
        return score


def encode(text: str, mask: int | None = None) -> list[list[bool]]:
    """The QR code for `text`: rows of modules, True is dark."""
    ver, data = _codewords(text)
    g = _Grid(ver)
    g.function_patterns()
    g.place(_interleave(ver, data))
    if mask is None:
        best = None
        for k in range(8):
            g.apply_mask(k)
            g.format_bits(k)
            p = g.penalty()
            if best is None or p < best[0]:
                best = (p, k)
            g.apply_mask(k)
        mask = best[1]
    g.apply_mask(mask)
    g.format_bits(mask)
    return g.m


def png(matrix: list[list[bool]], scale: int = 6, border: int = 4) -> bytes:
    """A black-on-white PNG of a QR code (8-bit grayscale)."""
    n = len(matrix)
    side = (n + 2 * border) * scale
    rows = []
    white = b"\xff" * (border * scale)
    for y in range(-border, n + border):
        if 0 <= y < n:
            line = white + b"".join((b"\x00" if v else b"\xff") * scale for v in matrix[y]) + white
        else:
            line = b"\xff" * side
        rows.extend([b"\x00" + line] * scale)

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))
