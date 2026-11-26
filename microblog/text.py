"""Safe text rendering and identicons. Output is built from escaped text only:
no tags or attributes from user content ever reach the page unescaped."""

from __future__ import annotations

import hashlib
import html
import re

from .schema import TAG_RE

_URL = re.compile(r"\bhttps?://[^\s<>\"']+[^\s<>\"'.,;:!?)\]]", re.IGNORECASE)
_CODE = re.compile(r"`([^`\n]+)`")
_BOLD = re.compile(r"\*\*([^*\n]+)\*\*")
_EM = re.compile(r"(?<![*\w])\*([^*\n]+)\*(?![*\w])")


def esc(s) -> str:
    return html.escape(str(s), quote=True)


def _inline(line: str, tag_href) -> str:
    """One escaped line: code spans are protected, then links, tags, emphasis."""
    parts = _CODE.split(line)
    out = []
    for i, part in enumerate(parts):
        if i % 2:
            out.append(f"<code>{esc(part)}</code>")
            continue
        chunks, pos = [], 0
        for m in _URL.finditer(part):
            chunks.append(_plain(part[pos:m.start()], tag_href))
            url = m.group(0)
            chunks.append(f'<a href="{esc(url)}" rel="nofollow noopener noreferrer">{esc(url)}</a>')
            pos = m.end()
        chunks.append(_plain(part[pos:], tag_href))
        out.append("".join(chunks))
    return "".join(out)


def _plain(s: str, tag_href) -> str:
    s = esc(s)
    s = _BOLD.sub(r"<strong>\1</strong>", s)
    s = _EM.sub(r"<em>\1</em>", s)
    if tag_href is not None:
        s = TAG_RE.sub(lambda m: f'<a class=tag href="{esc(tag_href(m.group(1).lower()))}">#{m.group(1)}</a>', s)
    return s


def render_text(text: str, tag_href=None) -> str:
    """Paragraphs on blank lines, <br> within; **bold**, *em*, `code`, bare
    http(s) URLs, #tags (linked via tag_href(tag) if given)."""
    paras = re.split(r"\n\s*\n", str(text).strip())
    return "".join(
        "<p>" + "<br>".join(_inline(line, tag_href) for line in p.split("\n")) + "</p>" for p in paras if p
    )


def identicon(seed: bytes, size: int = 40) -> str:
    """Deterministic 5x5 mirrored identicon as an inline SVG."""
    h = hashlib.sha256(b"coulomb-identicon\0" + seed).digest()
    hue = int.from_bytes(h[:2], "big") % 360
    cells = []
    for i in range(15):
        if h[2 + i] & 1:
            x, y = i // 5, i % 5
            for xx in {x, 4 - x}:
                cells.append(f'<rect x="{xx}" y="{y}" width="1" height="1"/>')
    return (f'<svg class=avatar width="{size}" height="{size}" viewBox="-0.5 -0.5 6 6" '
            f'xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><rect x="-0.5" y="-0.5" width="6" height="6" '
            f'fill="hsl({hue},40%,92%)"/><g fill="hsl({hue},55%,45%)">{"".join(cells)}</g></svg>')
