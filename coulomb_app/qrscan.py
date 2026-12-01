"""Reading QR codes from pictures, in pure Python (phones and browsers too).

    text = scan(width, height, gray)   # gray: bytes, one 0-255 value a pixel, rows top to bottom

Finds the three finder patterns, works out the code's size and (from the
alignment pattern, on version 2 and up) its perspective, samples the
modules, reads the format, unmasks, de-interleaves the blocks, corrects
errors (Reed-Solomon: Berlekamp-Massey, Chien, Forney) and decodes the
numeric, alphanumeric and byte segments. Returns None when it finds no code
it can read. Model 2 codes, any level, versions 1-40.
"""

from __future__ import annotations

from . import qr

# --- GF(256) ----------------------------------------------------------------------------------

EXP = [0] * 512
LOG = [0] * 256
_x = 1
for _i in range(255):
    EXP[_i] = _x
    LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    EXP[_i] = EXP[_i - 255]


def _mul(a: int, b: int) -> int:
    return 0 if a == 0 or b == 0 else EXP[LOG[a] + LOG[b]]


def _div(a: int, b: int) -> int:
    return 0 if a == 0 else EXP[(LOG[a] - LOG[b]) % 255]


def _eval(poly: list[int], x: int) -> int:
    """A polynomial given lowest degree first."""
    y = 0
    for c in reversed(poly):
        y = _mul(y, x) ^ c
    return y


def correct(block: list[int], ecc_len: int) -> list[int] | None:
    """The block (data + error correction) corrected, or None if it can't be."""
    n = len(block)
    synd = []
    for i in range(ecc_len):
        s, a = 0, EXP[i]
        for c in block:
            s = _mul(s, a) ^ c
        synd.append(s)
    if not any(synd):
        return block
    # Berlekamp-Massey: the error locator, lowest degree first
    c, b, length, m, bb = [1], [1], 0, 1, 1
    for k in range(ecc_len):
        d = synd[k]
        for i in range(1, length + 1):
            if i < len(c):
                d ^= _mul(c[i], synd[k - i])
        if d == 0:
            m += 1
            continue
        coef = _div(d, bb)
        shifted = [0] * m + [_mul(coef, x) for x in b]
        new = [(c[i] if i < len(c) else 0) ^ (shifted[i] if i < len(shifted) else 0)
               for i in range(max(len(c), len(shifted)))]
        if 2 * length <= k:
            b, length, bb, m = c, k + 1 - length, d, 1
        else:
            m += 1
        c = new
    if 2 * length > ecc_len:
        return None
    # Chien: byte j carries x^(n-1-j)
    where = [j for j in range(n) if _eval(c, EXP[(255 - (n - 1 - j)) % 255]) == 0]
    if len(where) != length:
        return None
    # Forney
    omega = [0] * ecc_len
    for i, s in enumerate(synd):
        for j, lc in enumerate(c):
            if i + j < ecc_len:
                omega[i + j] ^= _mul(s, lc)
    deriv = [c[i] if i % 2 == 1 else 0 for i in range(1, len(c))]
    out = list(block)
    for j in where:
        xpow = EXP[n - 1 - j]
        xinv = EXP[(255 - (n - 1 - j)) % 255]
        den = _eval(deriv, xinv)
        if den == 0:
            return None
        out[j] ^= _mul(xpow, _div(_eval(omega, xinv), den))
    for i in range(ecc_len):
        s, a = 0, EXP[i]
        for v in out:
            s = _mul(s, a) ^ v
        if s:
            return None
    return out


# --- from modules to text ---------------------------------------------------------------------

def _read_format(m: list[list[bool]]) -> tuple[int, int] | None:
    n = len(m)
    first = [m[i][8] for i in range(6)] + [m[7][8], m[8][8], m[8][7]] + [m[8][14 - i] for i in range(9, 15)]
    second = [m[8][n - 1 - i] for i in range(8)] + [m[n - 15 + i][8] for i in range(8, 15)]
    best = None
    for copy in (first, second):
        bits = sum(int(b) << i for i, b in enumerate(copy))
        for level in range(4):
            for mask in range(8):
                d = (bits ^ qr.format_word(level, mask)).bit_count()
                if best is None or d < best[0]:
                    best = (d, level, mask)
    return (best[1], best[2]) if best and best[0] <= 3 else None


def decode_modules(m: list[list[bool]]) -> str | None:
    """The text of a QR code given as its modules (True is dark)."""
    n = len(m)
    if n < 21 or (n - 17) % 4:
        return None
    ver = (n - 17) // 4
    fmt = _read_format(m)
    if fmt is None:
        return None
    level, mask = fmt
    g = qr._Grid(ver)
    g.function_patterns()
    test = qr.MASKS[mask]
    bits = []
    for right in range(n - 1, 0, -2):
        if right <= 6:
            right -= 1
        for vert in range(n):
            for j in range(2):
                x = right - j
                y = n - 1 - vert if (right + 1) & 2 == 0 else vert
                if not g.fn[y][x]:
                    bits.append(m[y][x] ^ test(x, y))
    raw = qr._raw_modules(ver) // 8
    words = [int("".join("1" if b else "0" for b in bits[i * 8:i * 8 + 8]), 2) for i in range(raw)]
    _, ecc_table, block_table = qr.LEVELS[level]
    nblocks, ecc_len = block_table[ver], ecc_table[ver]
    short = nblocks - raw % nblocks
    short_len = raw // nblocks
    blocks: list[list[int]] = [[] for _ in range(nblocks)]
    k = 0
    for i in range(short_len + 1):
        for j in range(nblocks):
            if i == short_len - ecc_len and j < short:  # (short blocks have one data byte fewer)
                continue
            if k < len(words):
                blocks[j].append(words[k])
                k += 1
    data: list[int] = []
    for j, blk in enumerate(blocks):
        fixed = correct(blk, ecc_len)
        if fixed is None:
            return None
        data += fixed[:len(blk) - ecc_len]
    return _segments(data, ver)


def _segments(data: list[int], ver: int) -> str | None:
    bits = "".join(f"{b:08b}" for b in data)
    pos, out = 0, []

    def take(k):
        nonlocal pos
        if pos + k > len(bits):
            raise IndexError
        v = int(bits[pos:pos + k], 2)
        pos += k
        return v

    group = 0 if ver <= 9 else 1 if ver <= 26 else 2
    try:
        while pos + 4 <= len(bits):
            mode = take(4)
            if mode == 0:
                break
            if mode == 0b0001:  # numeric
                count = take((10, 12, 14)[group])
                while count >= 3:
                    out.append(f"{take(10):03d}")
                    count -= 3
                if count == 2:
                    out.append(f"{take(7):02d}")
                elif count == 1:
                    out.append(str(take(4)))
            elif mode == 0b0010:  # alphanumeric
                count = take((9, 11, 13)[group])
                while count >= 2:
                    v = take(11)
                    out.append(qr.ALNUM[v // 45] + qr.ALNUM[v % 45])
                    count -= 2
                if count:
                    out.append(qr.ALNUM[take(6)])
            elif mode == 0b0100:  # bytes
                count = take((8, 16, 16)[group])
                raw = bytes(take(8) for _ in range(count))
                try:
                    out.append(raw.decode())
                except UnicodeDecodeError:
                    out.append(raw.decode("latin-1"))
            elif mode == 0b0111:  # ECI: (only UTF-8 and Latin-1 are read)
                take(8)
            else:
                return None
    except (IndexError, ValueError):
        return "".join(out) or None
    return "".join(out)


# --- from pixels to modules -------------------------------------------------------------------

def binarize(w: int, h: int, gray) -> list[bytearray]:
    """Rows of 1 (dark) / 0, by the mean of a window around each pixel
    (copes with shadows and uneven light)."""
    integ = [[0] * (w + 1) for _ in range(h + 1)]
    for y in range(h):
        row, acc, above, out = gray[y * w:(y + 1) * w], 0, integ[y], integ[y + 1]
        for x in range(w):
            acc += row[x]
            out[x + 1] = above[x + 1] + acc
    r = max(8, max(w, h) // 16)
    rows = []
    for y in range(h):
        y0, y1 = max(0, y - r), min(h, y + r + 1)
        top, bot = integ[y0], integ[y1]
        line = bytearray(w)
        row = gray[y * w:(y + 1) * w]
        for x in range(w):
            x0, x1 = max(0, x - r), min(w, x + r + 1)
            total = bot[x1] - bot[x0] - top[x1] + top[x0]
            if row[x] * (x1 - x0) * (y1 - y0) * 100 < total * 88:
                line[x] = 1
        rows.append(line)
    return rows


def _ratio_ok(c, center=3) -> bool:
    total = sum(c)
    if total < 7:
        return False
    mod = total / 7
    var = mod / 2
    return (abs(mod - c[0]) < var and abs(mod - c[1]) < var and abs(center * mod - c[2]) < center * var
            and abs(mod - c[3]) < var and abs(mod - c[4]) < var)


def _cross(img, w, h, cx, cy, dx, dy, maxc) -> tuple[float, float] | None:
    """Runs along a line through (cx, cy): the 1:1:3:1:1 centre along it."""
    def at(t):
        x, y = int(cx + dx * t), int(cy + dy * t)
        return img[y][x] if 0 <= x < w and 0 <= y < h else None

    counts = [0] * 5
    t = 0
    while at(t) == 1:
        counts[2] += 1
        t -= 1
    for k, want in ((1, 0), (0, 1)):
        while at(t) == want and counts[k] <= maxc:
            counts[k] += 1
            t -= 1
        if at(t) is None and k:
            return None
    start = t
    t = 1
    while at(t) == 1:
        counts[2] += 1
        t += 1
    for k, want in ((3, 0), (4, 1)):
        while at(t) == want and counts[k] <= maxc:
            counts[k] += 1
            t += 1
    if not _ratio_ok(counts):
        return None
    end = t
    del start
    return end - counts[4] - counts[3] - counts[2] / 2, sum(counts) / 7


def find_finders(img, w, h) -> list[tuple[float, float, float, int]]:
    """(x, y, module size, times seen) of finder-pattern candidates."""
    found: list[list[float]] = []
    step = max(1, h // 400)
    for y in range(0, h, step):
        row = img[y]
        counts, state = [0] * 5, 0
        for x in range(w + 1):
            v = row[x] if x < w else 0
            if v == 1:
                if state % 2 == 1:
                    state += 1
                counts[state] += 1
            else:
                if state % 2 == 0:
                    if state == 4:
                        if _ratio_ok(counts):
                            cx = x - counts[4] - counts[3] - counts[2] / 2
                            _add(img, w, h, cx, y, counts, found)
                        counts = [counts[2], counts[3], counts[4], 1, 0]
                        state = 3
                        continue
                    state += 1
                counts[state] += 1
    return [tuple(f) for f in found]


def _add(img, w, h, cx, cy, counts, found):
    maxc = counts[2]
    v = _cross(img, w, h, cx, cy, 0, 1, maxc * 2)
    if v is None:
        return
    ny = cy + v[0]
    hz = _cross(img, w, h, cx, ny, 1, 0, maxc * 2)
    if hz is None:
        return
    nx = cx + hz[0]
    size = (v[1] + hz[1] + sum(counts) / 7) / 3
    for f in found:
        if abs(f[0] - nx) <= size and abs(f[1] - ny) <= size and abs(f[2] - size) <= max(1.0, size / 2):
            k = f[3]
            f[0], f[1], f[2], f[3] = (f[0] * k + nx) / (k + 1), (f[1] * k + ny) / (k + 1), (f[2] * k + size) / (k + 1), k + 1
            return
    found.append([nx, ny, size, 1])


def _order(a, b, c):
    """(top left, top right, bottom left)."""
    def d(p, q):
        return (p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2

    pts = sorted([(d(b, c), a, b, c), (d(a, c), b, a, c), (d(a, b), c, a, b)], key=lambda t: t[0])
    _, tl, p, q = pts[-1]
    if (p[0] - tl[0]) * (q[1] - tl[1]) - (p[1] - tl[1]) * (q[0] - tl[0]) < 0:
        p, q = q, p
    return tl, p, q


def _solve(a: list[list[float]], b: list[float]) -> list[float] | None:
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(m[r][col]))
        if abs(m[piv][col]) < 1e-12:
            return None
        m[col], m[piv] = m[piv], m[col]
        for r in range(n):
            if r != col:
                f = m[r][col] / m[col][col]
                for k in range(col, n + 1):
                    m[r][k] -= f * m[col][k]
    return [m[i][n] / m[i][i] for i in range(n)]


def _homography(src, dst):
    """Maps module coordinates to pixels: four point pairs, or more (then
    the least-squares fit)."""
    a, b = [], []
    for (x, y), (u, v) in zip(src, dst, strict=True):
        a.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        b.append(u)
        a.append([0, 0, 0, x, y, 1, -v * x, -v * y])
        b.append(v)
    if len(a) > 8:  # normal equations
        at = list(zip(*a, strict=True))
        a, b = ([[sum(p * q for p, q in zip(r1, r2, strict=True)) for r2 in at] for r1 in at],
                [sum(p * q for p, q in zip(r1, b, strict=True)) for r1 in at])
    h = _solve(a, b)
    if h is None:
        return None

    def apply(x, y):
        z = h[6] * x + h[7] * y + 1
        return (h[0] * x + h[1] * y + h[2]) / z, (h[3] * x + h[4] * y + h[5]) / z

    return apply


def _alignment(img, w, h, est, mod, ux, uy):
    """The alignment pattern's centre near `est` (pixels); ux, uy: one module
    along the code's rows and columns."""
    best = None
    reach = int(mod * 8) + 2
    offsets = [(dx, dy, max(abs(dx), abs(dy))) for dy in range(-2, 3) for dx in range(-2, 3)]
    for oy in range(-reach, reach + 1):
        for ox in range(-reach, reach + 1):
            cx, cy = est[0] + ox, est[1] + oy
            score = 0
            for dx, dy, ring in offsets:
                x, y = int(cx + ux[0] * dx + uy[0] * dy), int(cy + ux[1] * dx + uy[1] * dy)
                if 0 <= x < w and 0 <= y < h and img[y][x] == (ring != 1):
                    score += 1
            if best is None or score > best[0] or (score == best[0] and ox * ox + oy * oy < best[3]):
                best = (score, cx, cy, ox * ox + oy * oy)
    return (best[1], best[2]) if best and best[0] >= 22 else None


def _sample(img, w, h, tl, tr, bl, dim, nudge=(0.0, 0.0)):
    mod = (tl[2] + tr[2] + bl[2]) / 3
    pts_src = [(3.5, 3.5), (dim - 3.5, 3.5), (3.5, dim - 3.5)]
    pts_dst = [(tl[0], tl[1]), (tr[0], tr[1]), (bl[0], bl[1])]
    br = (tr[0] - tl[0] + bl[0], tr[1] - tl[1] + bl[1])
    if dim > 21:
        k = 1 - 3 / (dim - 7)
        est = (tl[0] + k * (br[0] - tl[0]), tl[1] + k * (br[1] - tl[1]))
        span = dim - 7
        ux = ((tr[0] - tl[0]) / span, (tr[1] - tl[1]) / span)
        uy = ((bl[0] - tl[0]) / span, (bl[1] - tl[1]) / span)
        found = _alignment(img, w, h, est, mod, ux, uy)
        pts_src.append((dim - 6.5, dim - 6.5))
        pts_dst.append(found or est)
    else:  # (no alignment pattern: the corner is a guess, nudged by the caller)
        span = dim - 7
        pts_src.append((dim - 3.5, dim - 3.5))
        pts_dst.append((br[0] + nudge[0] * (tr[0] - tl[0]) / span + nudge[1] * (bl[0] - tl[0]) / span,
                        br[1] + nudge[0] * (tr[1] - tl[1]) / span + nudge[1] * (bl[1] - tl[1]) / span))
    f = _homography(pts_src, pts_dst)
    if f is None:
        return None
    ver = (dim - 17) // 4
    if ver >= 7:  # refine with every alignment pattern (perspective, a lens's curve)
        g = qr._Grid(ver)
        pos = g.alignment_positions()
        last = len(pos) - 1
        for i, ay in enumerate(pos):
            for j, ax in enumerate(pos):
                if (i, j) in ((0, 0), (0, last), (last, 0)):
                    continue
                px, py = f(ax + 0.5, ay + 0.5)
                qx, qy = f(ax + 1.5, ay + 0.5)
                rx, ry = f(ax + 0.5, ay + 1.5)
                local = _alignment(img, w, h, (px, py), max(1.0, ((qx - px) ** 2 + (qy - py) ** 2) ** 0.5) / 4,
                                   (qx - px, qy - py), (rx - px, ry - py))
                if local:
                    pts_src.append((ax + 0.5, ay + 0.5))
                    pts_dst.append(local)
        f = _homography(pts_src, pts_dst) or f
    out = []
    for y in range(dim):
        row = []
        for x in range(dim):
            px, py = f(x + 0.5, y + 0.5)
            ix, iy = int(px), int(py)
            if not (0 <= ix < w and 0 <= iy < h):
                return None
            row.append(img[iy][ix] == 1)
        out.append(row)
    return out


def _module_along(img, w, h, tl, tr, bl) -> float | None:
    """The module size measured across each finder along the code's own
    axes (runs along pixel rows are longer when the code is turned)."""
    sizes = []
    for p, q in ((tl, tr), (tl, bl)):
        dx, dy = q[0] - p[0], q[1] - p[1]
        n = (dx * dx + dy * dy) ** 0.5 or 1
        for f in (tl, tr, bl):
            got = _cross(img, w, h, f[0], f[1], dx / n, dy / n, int(f[2] * 6))
            if got:
                sizes.append(got[1])
    return sum(sizes) / len(sizes) if sizes else None


def scan_binary(img, w, h) -> str | None:
    cands = sorted(find_finders(img, w, h), key=lambda f: -f[3])[:8]
    tried = 0
    for i in range(len(cands)):
        for j in range(i + 1, len(cands)):
            for k in range(j + 1, len(cands)):
                a, b, c = cands[i], cands[j], cands[k]
                sizes = (a[2], b[2], c[2])
                if max(sizes) > 1.6 * min(sizes):
                    continue
                tl, tr, bl = _order(a, b, c)
                dtr = ((tr[0] - tl[0]) ** 2 + (tr[1] - tl[1]) ** 2) ** 0.5
                dbl = ((bl[0] - tl[0]) ** 2 + (bl[1] - tl[1]) ** 2) ** 0.5
                if not 0.7 < dtr / dbl < 1.4:
                    continue
                mod = _module_along(img, w, h, tl, tr, bl) or sum(sizes) / 3
                est = (dtr + dbl) / 2 / mod + 7
                guesses = [d for d in range(21, 178, 4) if 0.8 * est - 4 <= d <= 1.25 * est + 4]
                for d in sorted(guesses, key=lambda g: abs(g - est)):
                    if not 21 <= d <= 177:
                        continue
                    nudges = [(0.0, 0.0)]
                    if d == 21:  # version 1 has no alignment pattern: try the corner a little around
                        nudges += [(a / 2, b / 2) for a in range(-6, 7) for b in range(-6, 7) if a or b]
                    for nudge in nudges:
                        m = _sample(img, w, h, tl, tr, bl, d, nudge)
                        text = decode_modules(m) if m else None
                        if text is not None:
                            return text
                tried += 1
                if tried > 20:
                    return None
    return None


def scan(w: int, h: int, gray) -> str | None:
    """The text of a QR code in a grayscale picture, or None."""
    img = binarize(w, h, gray)
    text = scan_binary(img, w, h)
    if text is None:  # a light code on a dark background (some screens)
        text = scan_binary([bytearray(1 - v for v in row) for row in img], w, h)
    return text


def scan_rgba(w: int, h: int, rgba: bytes) -> str | None:
    """From RGBA pixels (a browser canvas)."""
    gray = bytes((rgba[i] * 77 + rgba[i + 1] * 150 + rgba[i + 2] * 29) >> 8 for i in range(0, len(rgba), 4))
    return scan(w, h, gray)
