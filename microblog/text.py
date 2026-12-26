"""Safe text rendering and identicons. Output is built from escaped text only:
no tags or attributes from user content ever reach the page unescaped.

Beyond the base subset, a text may use render features (design C.H.5), each
named by a `syntax` link on its record (`syntax_in` finds them when it's
written) and drawn only where the site runs it; elsewhere the text shows as
written:

    headings    # to #### at the start of a line
    images      a line ![alt](embed:N): the record's Nth embed, placed there
    footnotes   [^name] in the text, and a line [^name]: the note
    math        $inline$ and $$display$$ TeX, as MathML (microblog.tex)
"""

from __future__ import annotations

import hashlib
import html
import re

from coulomb import handles, square_refs
from coulomb.mentions import MENTION_RE

from .schema import TAG_RE

_URL = re.compile(r"\bhttps?://[^\s<>\"']+[^\s<>\"'.,;:!?)\]]", re.IGNORECASE)
_LINK = re.compile(r"\[([^\]\n]{1,300})\]\(@(" + handles.TEXT + r")\)|"  # ([text](@handle): a mention)
                   r"\[([^\]\n]{1,300})\]\((https?://[^\s<>\"')]+)\)|"
                   r"\[([^\]\n]{1,300})\]\(\+(" + square_refs.TEXT + r")\)|"  # ([text](+name): a square)
                   + _URL.pattern, re.IGNORECASE)
_CODE = re.compile(r"`([^`\n]+)`")
_BOLD = re.compile(r"\*\*([^*\n]+)\*\*")
_EM = re.compile(r"(?<![*\w])\*([^*\n]+)\*(?![*\w])")
_DEL = re.compile(r"~~([^~\n]+)~~")
_ITEM = re.compile(r"^\s{0,3}(?:([-*•])|(\d{1,3})[.)])\s+(.*)$")
_QUOTE = re.compile(r"^\s{0,3}>\s?(.*)$")
_A = ' rel="nofollow noopener noreferrer"'
MAX_DEPTH = 3  # quotes within quotes
FEATURES = ("headings", "images", "footnotes", "math")
_HEADING = re.compile(r"^(#{1,4})\s+(\S.*?)\s*#*\s*$")
_IMAGE = re.compile(r"^\s*!\[([^\]\n]{0,1000})\]\(embed:(\d{1,2})\)\s*$")
_NOTE_REF = re.compile(r"\[\^([\w-]{1,32})\]")
_NOTE_DEF = re.compile(r"^\[\^([\w-]{1,32})\]:\s?(.*)$")
_MATH = re.compile(r"(?<![\\$])\$(?=[^\s$])([^$\n]{1,2000}?)(?<=[^\s\\])\$(?![\d$])")
_DISPLAY = re.compile(r"^\s*\$\$")


def syntax_in(text: str) -> set[str]:
    """The render features a text uses (its record's `syntax` links)."""
    out = set()
    in_code = False
    for line in str(text).split("\n"):
        if line.lstrip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if _HEADING.match(line):
            out.add("headings")
        if _IMAGE.match(line):
            out.add("images")
        if _NOTE_REF.search(line):
            out.add("footnotes")
        if _DISPLAY.match(line) or _MATH.search(_CODE.sub("", line)):
            out.add("math")
    return out


def first_paragraph(text: str, limit: int = 600) -> str:
    """A text's first paragraph of prose (not a heading, image, code or note), for a
    collapsed card; cut at `limit` characters."""
    for block in re.split(r"\n\s*\n", str(text).strip()):
        b = block.strip()
        if not b or _HEADING.match(b.split("\n")[0]) or _IMAGE.match(b) or b.startswith(("```", "$$", "[^")):
            continue
        return b if len(b) <= limit else b[:limit].rsplit(" ", 1)[0] + "…"
    return ""


class _Ctx:
    """What one render_text call carries down: its features, how embeds are drawn, its footnotes."""

    def __init__(self, features, image, anchor):
        self.features, self.image, self.anchor = frozenset(features or ()), image, anchor
        self.notes: dict[str, int] = {}

    def ref(self, m) -> str:
        name = m.group(1)
        n = self.notes.setdefault(name, len(self.notes) + 1)
        return (f'<sup class=fn><a href="#{esc(self.anchor)}fn-{esc(name)}" id="{esc(self.anchor)}fr-{esc(name)}">'
                f"{n}</a></sup>")


def esc(s) -> str:
    return html.escape(str(s), quote=True)


def _inline(line: str, tag_href, at_href=None, ctx: _Ctx | None = None) -> str:
    """One escaped line: code spans are protected (and math, where it's on), then links
    ([text](url) and bare URLs), tags, emphasis (and footnote marks)."""
    parts = _CODE.split(line)
    out = []
    for i, part in enumerate(parts):
        if i % 2:
            out.append(f"<code>{esc(part)}</code>")
            continue
        if ctx is not None and "math" in ctx.features:
            from .tex import to_mathml

            pieces = _MATH.split(part)
            out.append("".join(to_mathml(p) if j % 2 else _links_in(p, tag_href, at_href, ctx)
                               for j, p in enumerate(pieces)))
            continue
        out.append(_links_in(part, tag_href, at_href, ctx))
    return "".join(out)


def _links_in(part: str, tag_href, at_href, ctx: _Ctx | None) -> str:
    chunks, pos = [], 0
    for m in _LINK.finditer(part):
        chunks.append(_plain(part[pos:m.start()], tag_href, at_href, ctx))
        if m.group(2) is not None:  # [text](@handle)
            chunks.append(_mention_link(m.group(1), m.group(2), at_href))
        elif m.group(3) is not None:  # [text](url): the text, without links of its own
            chunks.append(f'<a href="{esc(m.group(4))}"{_A}>{_plain(m.group(3), None)}</a>')
        elif m.group(6) is not None:  # [text](+name): the text, linked to the square it meant
            k = square_refs.key(m.group(6))
            href = at_href("+" + k) if k and at_href is not None else None
            label = _plain(m.group(5), None)
            chunks.append(f'<a class=square-ref href="{esc(href)}" title="+{esc(k)}">{label}</a>' if href else label)
        else:
            chunks.append(f'<a href="{esc(m.group(0))}"{_A}>{esc(m.group(0))}</a>')
        pos = m.end()
    chunks.append(_plain(part[pos:], tag_href, at_href, ctx))
    return "".join(chunks)


def _plain(s: str, tag_href, at_href=None, ctx: _Ctx | None = None) -> str:
    s = esc(s.replace("\x00", ""))
    refs: list[str] = []
    if ctx is not None and "footnotes" in ctx.features:  # (marked now, drawn last: tags don't read into them)
        s = _NOTE_REF.sub(lambda m: refs.append(ctx.ref(m)) or f"\x00{len(refs) - 1}\x00", s)
    s = _BOLD.sub(r"<strong>\1</strong>", s)
    s = _EM.sub(r"<em>\1</em>", s)
    s = _DEL.sub(r"<del>\1</del>", s)
    if tag_href is not None:
        s = TAG_RE.sub(lambda m: f'<a class=tag href="{esc(tag_href(m.group(1).lower()))}">#{m.group(1)}</a>', s)
    if at_href is not None:
        s = MENTION_RE.sub(lambda m: _at(m, at_href), s)
        s = square_refs.REF_RE.sub(lambda m: _square(m, at_href), s)
    if refs:
        s = re.sub("\x00(\\d+)\x00", lambda m: refs[int(m.group(1))], s)
    return s


def _at(m, at_href) -> str:
    k = handles.key(m.group(1))
    href = at_href(k) if k else None
    if not href:
        return m.group(0)
    text, flag = handles.shown(k) if handles.kind(k) != "local" else (m.group(1), False)
    return f'<a class="mention h-card u-url{" odd" if flag else ""}" href="{esc(href)}">@{esc(text)}</a>'


def _square(m, at_href) -> str:
    """+name: linked to the square its writer meant (`coulomb.square_refs`; at_href("+name"))."""
    k = square_refs.key(m.group(1))
    href = at_href("+" + k) if k else None
    return f'<a class=square-ref href="{esc(href)}">+{esc(m.group(1))}</a>' if href else m.group(0)


def _mention_link(text: str, written: str, at_href) -> str:
    """[text](@handle): the text, linked to whom the handle meant. Its handle shows on hover; beside
    it too when the text reads like a handle that isn't it, and it's flagged when either the text
    mixes scripts or the handle reads like another (`coulomb.handles.odd`, `shown`)."""
    k = handles.key(written)
    href = at_href(k) if k and at_href is not None else None
    label = _plain(text, None)
    if not href:
        return label
    seen, flag = handles.shown(k) if handles.kind(k) != "local" else (k, False)
    said = handles.key(text.strip().removeprefix("@"))  # (text that reads as a handle: @bob, bob@host, a.example)
    beside = said is not None and said != k and (text.strip().startswith("@") or handles.kind(said) != "local")
    cls = "mention h-card u-url" + (" odd" if flag or handles.odd(text) else "")
    return (f'<a class="{cls}" href="{esc(href)}" title="@{esc(seen)}">{label}</a>'
            + (f' <span class=handle>(@{esc(seen)})</span>' if beside else ""))


def render_text(text: str, tag_href=None, _depth: int = 0, at_href=None, features=(), image=None,
                anchor: str = "", _ctx: _Ctx | None = None) -> str:
    """A markdown subset, the same for posts and messages: paragraphs on blank
    lines, <br> within; **bold**, *em*, ~~struck~~, `code`, ``` blocks ```,
    > quotes, - and 1. lists, [text](https://…) and bare http(s) URLs, #tags
    (linked via tag_href(tag) if given), @mentions (via at_href(handle), when
    it gives an address). Built from escaped text only.

    `features`: the render features to draw (FEATURES; the rest show as written);
    `image(n, alt)`: the HTML for embed n (None: its alt text shows instead);
    `anchor`: what footnote ids start with (unique on a page that shows several texts)."""
    ctx = _ctx if _ctx is not None else _Ctx(features, image, anchor)
    f = ctx.features
    lines = str(text).strip().split("\n")
    out: list[str] = []
    para: list[str] = []
    defs: dict[str, str] = {}

    def flush():
        if para:
            out.append("<p>" + "<br>".join(_inline(x, tag_href, at_href, ctx) for x in para) + "</p>")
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
        elif "math" in f and _DISPLAY.match(line):
            from .tex import to_mathml

            flush()
            body, j = line.strip()[2:], i
            while not body.rstrip().endswith("$$") and j + 1 < len(lines):
                j += 1
                body += "\n" + lines[j]
            out.append(to_mathml(body.rstrip()[:-2] if body.rstrip().endswith("$$") else body, display=True))
            i = j + 1
        elif "headings" in f and (m := _HEADING.match(line)):
            flush()
            n = len(m.group(1)) + 1
            out.append(f"<h{n}>{_inline(m.group(2), tag_href, at_href, ctx)}</h{n}>")
            i += 1
        elif "images" in f and (m := _IMAGE.match(line)):
            flush()
            got = ctx.image(int(m.group(2)), m.group(1)) if ctx.image is not None else None
            out.append(got if got is not None else f"<p class=noimg>[image: {esc(m.group(1))}]</p>")
            i += 1
        elif "footnotes" in f and _depth == 0 and (m := _NOTE_DEF.match(line)):
            flush()
            defs[m.group(1)] = m.group(2)
            i += 1
        elif not line.strip():
            flush()
            i += 1
        elif _QUOTE.match(line) and _depth < MAX_DEPTH:
            flush()
            quoted = []
            while i < len(lines) and (m := _QUOTE.match(lines[i])):
                quoted.append(m.group(1))
                i += 1
            out.append(f"<blockquote>{render_text(chr(10).join(quoted), tag_href, _depth + 1, at_href, _ctx=ctx)}"
                       "</blockquote>")
        elif m := _ITEM.match(line):
            flush()
            ordered, items = m.group(2) is not None, []
            while i < len(lines) and (m := _ITEM.match(lines[i])) and (m.group(2) is not None) == ordered:
                items.append(f"<li>{_inline(m.group(3), tag_href, at_href, ctx)}</li>")
                i += 1
            out.append(f"<{'ol' if ordered else 'ul'}>{''.join(items)}</{'ol' if ordered else 'ul'}>")
        else:
            para.append(line)
            i += 1
    flush()
    if defs:  # (notes in the order they're first referred to; unreferred ones after)
        for name in defs:
            ctx.notes.setdefault(name, len(ctx.notes) + 1)
        a = esc(ctx.anchor)
        items = "".join(f'<li id="{a}fn-{esc(n)}">{_inline(defs[n], tag_href, at_href, ctx)} '
                        f'<a href="#{a}fr-{esc(n)}" aria-label="back">↩</a></li>'
                        for n in sorted(defs, key=ctx.notes.get))
        out.append(f"<ol class=notes>{items}</ol>")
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
