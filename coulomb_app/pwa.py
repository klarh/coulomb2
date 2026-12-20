"""The web front end as an installable app: its manifest, its icons (drawn
here, no image files) and the page shown when there's no network.

The service worker (sw.js, scope /app/) keeps only what can't go stale:
files whose URL carries their content's hash (`?v=`), and the offline page.
Pages themselves are never cached: they hold an account's posts and
messages, and the server draws them anew each time.
"""

from __future__ import annotations

import functools
import json
import math
import struct
import zlib

NAME = "Coulomb"
ACCENT = (0x2A, 0x6F, 0xDB)  # (microblog.render's --accent)
LIGHT, DARK = "#ffffff", "#14181c"  # (its --bg, light and dark)
ICONS = {"/app/icon-192.png": 192, "/app/icon-512.png": 512, "/app/icon-180.png": 180}


@functools.cache
def icon(size: int) -> bytes:
    """A white "C" on the accent colour, filling the square: the mark sits
    inside the middle 80%, so a maskable icon cut to any shape keeps it."""
    c = (size - 1) / 2
    r, half = size * 0.22, size * 0.045  # (the ring's radius; half its width)
    gap = math.radians(42)  # (half the opening, to the right)
    ends = [(r * math.cos(gap), s * r * math.sin(gap)) for s in (1, -1)]
    rows = []
    for py in range(size):
        y = py - c
        row = bytearray(b"\x00")
        for px in range(size):
            x = px - c
            if abs(math.atan2(y, x)) > gap:
                d = abs(math.hypot(x, y) - r) - half
            else:  # (the round ends)
                d = min(math.hypot(x - ex, y - ey) for ex, ey in ends) - half
            a = min(1.0, max(0.0, 0.5 - d))
            row += bytes(round(ch + (255 - ch) * a) for ch in ACCENT)
        rows.append(bytes(row))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(rows), 9)) + chunk(b"IEND", b""))


def manifest() -> bytes:
    hexa = "#" + bytes(ACCENT).hex()
    return json.dumps({
        "name": NAME, "short_name": NAME, "id": "/app/", "start_url": "/app/", "scope": "/app/",
        "display": "standalone", "background_color": LIGHT, "theme_color": hexa,
        # (Android: the app in the share sheet; a shared page becomes a post about it, `Web._get`)
        "share_target": {"action": "/app/share", "method": "GET",
                         "params": {"title": "title", "text": "text", "url": "url"}},
        "icons": [{"src": "/app/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                  {"src": "/app/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                  {"src": "/app/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}],
    }).encode()


def head() -> str:
    """What every page's <head> carries for it."""
    # (with cookies: a sign-in in front of the server, like Cloudflare Access, lets it through)
    return ("<link rel=manifest href=/app/manifest.webmanifest crossorigin=use-credentials><link rel=icon href=/app/icon-192.png>"
            "<link rel=apple-touch-icon href=/app/icon-180.png><meta name=apple-mobile-web-app-capable content=yes>"
            f"<meta name=mobile-web-app-capable content=yes><meta name=apple-mobile-web-app-title content={NAME}>"
            f"<meta name=theme-color content='{LIGHT}' media='(prefers-color-scheme: light)'>"
            f"<meta name=theme-color content='{DARK}' media='(prefers-color-scheme: dark)'>")


def offline(style: str) -> bytes:
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8>{head()}"
            "<meta name=viewport content='width=device-width,initial-scale=1'><title>Offline · Coulomb</title>"
            f"<link rel=stylesheet href={style}></head><body><header class='site app'><a class=me href=/app/><b>Coulomb</b></a></header>"
            "<main><p>You're offline.</p>"
            "<p><a href=/app/>Try again</a></p></main></body></html>").encode()
