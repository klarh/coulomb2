"""The web front end as installable apps, one for each projection (social, chat, gallery:
APPS): their manifests, their icons (drawn here, no image files) and the page shown when
there's no network. The app with no server carries the same (static_build: addressed from its
folder) with its own service worker (static_sw.js).

The service worker (sw.js, scope /app/) keeps only what can't go stale:
files whose URL carries their content's hash (`?v=`), and the offline page.
Pages themselves are never cached: they hold an account's posts and
messages, and the server draws them anew each time.
"""

from __future__ import annotations

import functools
import itertools
import json
import math
import re
import struct
import zlib

NAME = "Coulomb"
ACCENT = (0x2A, 0x6F, 0xDB)  # (microblog.render's --accent)
LIGHT, DARK = "#ffffff", "#14181c"  # (its --bg, light and dark)

# Each projection installs as an app of its own: its name, the Coulomb "C" tinted its colour, and
# its menu icon (webpage.ICON) inside it. `home`: where it opens, under the app's folder.
APPS = {
    "social": {"name": "Coulomb Social", "tint": ACCENT, "mark": "feed", "home": ""},
    "chat": {"name": "Coulomb Chat", "tint": (0x1B, 0x7F, 0x55), "mark": "chat", "home": "messages"},
    "gallery": {"name": "Coulomb Gallery", "tint": (0xA8, 0x3B, 0x86), "mark": "image", "home": "gallery"},
}
SIZES = (192, 512, 180)  # (180: Apple's home screen)


def manifest_name(app: str) -> str:
    return "manifest.webmanifest" if app == "social" else f"manifest-{app}.webmanifest"


def icon_name(app: str, size: int) -> str:
    return f"icon-{size}.png" if app == "social" else f"icon-{app}-{size}.png"


ICONS = {"/app/" + icon_name(a, n): (a, n) for a in APPS for n in SIZES}  # (the server's: path -> (app, size))
MANIFESTS = {"/app/" + manifest_name(a): a for a in APPS}


def manifest(app: str = "social", base: str = "/app/") -> bytes:
    """One projection's manifest; `base`: the app's folder, as its pages are addressed (the
    server's /app/; the app with no server's "./", next to the manifest). Its id is where it
    opens: each projection is an app of its own."""
    a = APPS[app]
    out = {
        "name": a["name"], "short_name": a["name"], "start_url": base + a["home"], "scope": base,
        "display": "standalone", "background_color": LIGHT, "theme_color": "#" + bytes(a["tint"]).hex(),
        "icons": [{"src": base + icon_name(app, 192), "sizes": "192x192", "type": "image/png", "purpose": "any"},
                  {"src": base + icon_name(app, 512), "sizes": "512x512", "type": "image/png", "purpose": "any"},
                  {"src": base + icon_name(app, 512), "sizes": "512x512", "type": "image/png", "purpose": "maskable"}],
    }
    if app == "social":  # (Android: the app in the share sheet; a shared page becomes a post about it, `Web._get`)
        out["share_target"] = {"action": base + "share", "method": "GET",
                               "params": {"title": "title", "text": "text", "url": "url"}}
    return json.dumps(out).encode()


def head(app: str = "social") -> str:
    """What every page's <head> carries for it: its projection's manifest and icons (app.js
    keeps them in step as pages change in place)."""
    a = APPS.get(app) or APPS["social"]
    # (with cookies: a sign-in in front of the server, like Cloudflare Access, lets it through)
    return (f"<link rel=manifest href=/app/{manifest_name(app)} crossorigin=use-credentials>"
            f"<link rel=icon href=/app/{icon_name(app, 192)}>"
            f"<link rel=apple-touch-icon href=/app/{icon_name(app, 180)}><meta name=apple-mobile-web-app-capable content=yes>"
            f"<meta name=mobile-web-app-capable content=yes><meta name=apple-mobile-web-app-title content='{a['name']}'>"
            f"<meta name=theme-color content='{LIGHT}' media='(prefers-color-scheme: light)'>"
            f"<meta name=theme-color content='{DARK}' media='(prefers-color-scheme: dark)'>")


# --- the icons: strokes as line segments, each drawn where it reaches (no image library) -------

def _shapes(svg: str) -> list[list[tuple[float, float]]]:
    """A webpage.ICON's strokes (24x24 units) as polylines: its paths (M L H V Z, absolute or
    relative), circles and rectangles (rounded corners too)."""
    out = []
    for tag, attrs in re.findall(r"<(path|circle|rect)\b([^>]*)>", svg):
        at = {k: q1 or q2 or q3 for k, q1, q2, q3 in re.findall(r"(\w+)=(?:'([^']*)'|\"([^\"]*)\"|([^\s/>]+))", attrs)}
        f = lambda k, d=0.0: float(at.get(k, d))  # noqa: B023
        if tag == "circle":
            cx, cy, r = f("cx"), f("cy"), f("r")
            out.append([(cx + r * math.cos(t * math.tau / 48), cy + r * math.sin(t * math.tau / 48)) for t in range(49)])
        elif tag == "rect":
            x, y, w, h, rx = f("x"), f("y"), f("width"), f("height"), f("rx")
            pts = []
            for cx, cy, t0 in ((x + w - rx, y + rx, -90), (x + w - rx, y + h - rx, 0), (x + rx, y + h - rx, 90),
                               (x + rx, y + rx, 180)):
                pts += [(cx + rx * math.cos(math.radians(t0 + 10 * i)), cy + rx * math.sin(math.radians(t0 + 10 * i)))
                        for i in range(10)]
            out.append([*pts, pts[0]])
        else:
            line: list = []
            x = y = 0.0
            toks = re.findall(r"[MLHVZmlhvz]|-?\d*\.?\d+", at["d"])
            i, cmd = 0, ""
            while i < len(toks):
                if toks[i].isalpha():
                    cmd, i = toks[i], i + 1
                    if cmd in "Zz":
                        if line:
                            line.append(line[0])
                        continue
                n = lambda: float(toks[i])  # noqa: B023
                if cmd in "Mm":
                    x, y = (x + n(), y + float(toks[i + 1])) if cmd == "m" and line else (n(), float(toks[i + 1]))
                    i += 2
                    if line:
                        out.append(line)
                    line, cmd = [(x, y)], "l" if cmd == "m" else "L"
                    continue
                if cmd in "Ll":
                    x, y = (x + n(), y + float(toks[i + 1])) if cmd == "l" else (n(), float(toks[i + 1]))
                    i += 2
                elif cmd in "Hh":
                    x, i = (x + n() if cmd == "h" else n()), i + 1
                elif cmd in "Vv":
                    y, i = (y + n() if cmd == "v" else n()), i + 1
                else:
                    raise ValueError(f"not drawn here: {cmd}")
                line.append((x, y))
            if line:
                out.append(line)
    return out


def _stroke(cov: list, size: int, line, half: float):
    """Coverage (0..1, the most of any) of a stroke `half` wide each side along `line`, round
    ended and joined, antialiased."""
    for (ax, ay), (bx, by) in itertools.pairwise(line):
        dx, dy = bx - ax, by - ay
        ll = dx * dx + dy * dy or 1e-12
        for py in range(max(0, int(min(ay, by) - half - 1)), min(size, int(max(ay, by) + half + 2))):
            row = py * size
            for px in range(max(0, int(min(ax, bx) - half - 1)), min(size, int(max(ax, bx) + half + 2))):
                t = min(1.0, max(0.0, ((px - ax) * dx + (py - ay) * dy) / ll))
                a = 0.5 - (math.hypot(px - ax - t * dx, py - ay - t * dy) - half)
                if a > cov[row + px]:
                    cov[row + px] = min(1.0, a)


@functools.cache
def icon(size: int, app: str = "social") -> bytes:
    """The Coulomb "C" (white, open to the right) on the projection's colour, filling the square,
    with its menu icon inside: within the middle 80%, so a maskable icon cut to any shape keeps
    them."""
    from .webpage import ICON

    a = APPS[app]
    c = (size - 1) / 2
    cov = [0.0] * (size * size)
    r, gap = size * 0.34, math.radians(42)  # (the ring's radius; half its opening)
    arc = [(c + r * math.cos(t), c + r * math.sin(t))
           for t in (gap + (math.tau - 2 * gap) * i / 96 for i in range(97))]
    _stroke(cov, size, arc, size * 0.03)
    k = size * 0.40 / 24  # (the mark: 24 units across, 40% of the icon)
    for line in _shapes(ICON[a["mark"]]):
        _stroke(cov, size, [(c + (x - 12) * k, c + (y - 12) * k) for x, y in line], 1.25 * k)
    tint = a["tint"]
    rows = b"".join(b"\x00" + bytes(round(ch + (255 - ch) * cov[py * size + px]) for px in range(size) for ch in tint)
                    for py in range(size))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b""))


def offline(style: str) -> bytes:
    return (f"<!doctype html><html lang=en><head><meta charset=utf-8>{head()}"
            "<meta name=viewport content='width=device-width,initial-scale=1'><title>Offline · Coulomb</title>"
            f"<link rel=stylesheet href={style}></head><body><header class='site app'><a class=me href=/app/><b>Coulomb</b></a></header>"
            "<main><p>You're offline.</p>"
            "<p><a href=/app/>Try again</a></p></main></body></html>").encode()
