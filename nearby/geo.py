"""Map cells (geohash): a point's cell at a precision is a prefix of its
cell at any finer one, so "near" is a few prefix scans."""

from __future__ import annotations

import math

_B32 = "0123456789bcdefghjkmnpqrstuvwxyz"
EARTH_KM = 6371.0


def encode(lat: float, lon: float, precision: int) -> str:
    lo_lat, hi_lat, lo_lon, hi_lon = -90.0, 90.0, -180.0, 180.0
    out, bits, ch, even = [], 0, 0, True
    while len(out) < precision:
        if even:
            mid = (lo_lon + hi_lon) / 2
            ch = ch * 2 + (lon >= mid)
            lo_lon, hi_lon = (mid, hi_lon) if lon >= mid else (lo_lon, mid)
        else:
            mid = (lo_lat + hi_lat) / 2
            ch = ch * 2 + (lat >= mid)
            lo_lat, hi_lat = (mid, hi_lat) if lat >= mid else (lo_lat, mid)
        even, bits = not even, bits + 1
        if bits == 5:
            out.append(_B32[ch])
            bits, ch = 0, 0
    return "".join(out)


def bounds(cell: str) -> tuple[float, float, float, float]:
    """(lat lo, lat hi, lon lo, lon hi) of a cell."""
    lo_lat, hi_lat, lo_lon, hi_lon = -90.0, 90.0, -180.0, 180.0
    even = True
    for c in cell:
        v = _B32.index(c)
        for i in range(4, -1, -1):
            bit = (v >> i) & 1
            if even:
                mid = (lo_lon + hi_lon) / 2
                lo_lon, hi_lon = (mid, hi_lon) if bit else (lo_lon, mid)
            else:
                mid = (lo_lat + hi_lat) / 2
                lo_lat, hi_lat = (mid, hi_lat) if bit else (lo_lat, mid)
            even = not even
    return lo_lat, hi_lat, lo_lon, hi_lon


def around(cell: str) -> list[str]:
    """The cell and the eight that touch it (fewer at the poles)."""
    lo_lat, hi_lat, lo_lon, hi_lon = bounds(cell)
    dlat, dlon = hi_lat - lo_lat, hi_lon - lo_lon
    clat, clon = (lo_lat + hi_lat) / 2, (lo_lon + hi_lon) / 2
    out = []
    for i in (-1, 0, 1):
        for j in (-1, 0, 1):
            lat = clat + i * dlat
            if -90 < lat < 90:
                c = encode(lat, (clon + j * dlon + 180) % 360 - 180, len(cell))
                if c not in out:
                    out.append(c)
    return out


def km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance."""
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * EARTH_KM * math.asin(min(1.0, math.sqrt(h)))


def band(d: float) -> float:
    """A distance as shown: under 1 km as "1", then whole km (moving and asking again doesn't pin anyone down)."""
    return 1.0 if d < 1 else float(math.ceil(d))
