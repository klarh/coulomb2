"""Safe text rendering and identicons. Output is built from escaped text only:
no tags or attributes from user content ever reach the page unescaped."""

from __future__ import annotations

import hashlib
import html
import re

from coulomb.mentions import MENTION_RE

from .schema import TAG_RE

_URL = re.compile(r"\bhttps?://[^\s<>\"']+[^\s<>\"'.,;:!?)\]]", re.IGNORECASE)
_LINK = re.compile(r"\[([^\]\n]{1,300})\]\((https?://[^\s<>\"')]+)\)|" + _URL.pattern, re.IGNORECASE)
_CODE = re.compile(r"`([^`\n]+)`")
_BOLD = re.compile(r"\*\*([^*\n]+)\*\*")
_EM = re.compile(r"(?<![*\w])\*([^*\n]+)\*(?![*\w])")
_DEL = re.compile(r"~~([^~\n]+)~~")
_ITEM = re.compile(r"^\s{0,3}(?:([-*•])|(\d{1,3})[.)])\s+(.*)$")
_QUOTE = re.compile(r"^\s{0,3}>\s?(.*)$")
_A = ' rel="nofollow noopener noreferrer"'
MAX_DEPTH = 3  # quotes within quotes


def esc(s) -> str:
    return html.escape(str(s), quote=True)


def _inline(line: str, tag_href, at_href=None) -> str:
    """One escaped line: code spans are protected, then links ([text](url) and
    bare URLs), tags, emphasis."""
    parts = _CODE.split(line)
    out = []
    for i, part in enumerate(parts):
        if i % 2:
            out.append(f"<code>{esc(part)}</code>")
            continue
        chunks, pos = [], 0
        for m in _LINK.finditer(part):
            chunks.append(_plain(part[pos:m.start()], tag_href, at_href))
            if m.group(1) is not None:  # [text](url): the text, without links of its own
                chunks.append(f'<a href="{esc(m.group(2))}"{_A}>{_plain(m.group(1), None)}</a>')
            else:
                chunks.append(f'<a href="{esc(m.group(0))}"{_A}>{esc(m.group(0))}</a>')
            pos = m.end()
        chunks.append(_plain(part[pos:], tag_href, at_href))
        out.append("".join(chunks))
    return "".join(out)


def _plain(s: str, tag_href, at_href=None) -> str:
    s = esc(s)
    s = _BOLD.sub(r"<strong>\1</strong>", s)
    s = _EM.sub(r"<em>\1</em>", s)
    s = _DEL.sub(r"<del>\1</del>", s)
    if tag_href is not None:
        s = TAG_RE.sub(lambda m: f'<a class=tag href="{esc(tag_href(m.group(1).lower()))}">#{m.group(1)}</a>', s)
    if at_href is not None:
        s = MENTION_RE.sub(lambda m: _at(m, at_href), s)
    return s


def _at(m, at_href) -> str:
    href = at_href(m.group(1).lower())
    return f'<a class="mention h-card u-url" href="{esc(href)}">@{m.group(1)}</a>' if href else m.group(0)


def render_text(text: str, tag_href=None, _depth: int = 0, at_href=None) -> str:
    """A markdown subset, the same for posts and messages: paragraphs on blank
    lines, <br> within; **bold**, *em*, ~~struck~~, `code`, ``` blocks ```,
    > quotes, - and 1. lists, [text](https://…) and bare http(s) URLs, #tags
    (linked via tag_href(tag) if given), @mentions (via at_href(handle), when
    it gives an address). Built from escaped text only."""
    lines = str(text).strip().split("\n")
    out: list[str] = []
    para: list[str] = []

    def flush():
        if para:
            out.append("<p>" + "<br>".join(_inline(x, tag_href, at_href) for x in para) + "</p>")
            para.clear()

    i = 0
    while i < len(lines):
        line = lines[i]
        if line.lstrip().startswith("```"):
            flush()
            j, code = i + 1, []
            while j < len(lines) and not lines[j].lstrip().startswith("```"):
                code.append(lines[j])
                j += 1
            out.append(f"<pre><code>{esc(chr(10).join(code))}</code></pre>")
            i = j + 1
        elif not line.strip():
            flush()
            i += 1
        elif _QUOTE.match(line) and _depth < MAX_DEPTH:
            flush()
            quoted = []
            while i < len(lines) and (m := _QUOTE.match(lines[i])):
                quoted.append(m.group(1))
                i += 1
            out.append(f"<blockquote>{render_text(chr(10).join(quoted), tag_href, _depth + 1, at_href)}</blockquote>")
        elif m := _ITEM.match(line):
            flush()
            ordered, items = m.group(2) is not None, []
            while i < len(lines) and (m := _ITEM.match(lines[i])) and (m.group(2) is not None) == ordered:
                items.append(f"<li>{_inline(m.group(3), tag_href, at_href)}</li>")
                i += 1
            out.append(f"<{'ol' if ordered else 'ul'}>{''.join(items)}</{'ol' if ordered else 'ul'}>")
        else:
            para.append(line)
            i += 1
    flush()
    return "".join(out)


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
