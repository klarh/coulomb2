"""The app's look: small widget helpers that read well on every backend
(layout, font sizes, a few accent colors via Pack), plus, in a browser, a
stylesheet and component variants (WebAwesome) for cards, pills, wrapping
text and dark mode.

Text safety: toga-web's Label, Button and Switch set innerHTML, and post
text, names and error messages come from other people's sites. `Text`,
`button` and `switch` escape on the web, so nothing anyone publishes can run
script in this page (which could drive the client: post as you, change
where you publish). Use them for every label; never toga.Label/Button/Switch
directly. Images are shown from bytes whose type is checked (`picture`).
"""

from __future__ import annotations

import html
import sys

import toga
from toga.style import Pack

WEB = sys.platform == "emscripten"
M = 8  # base spacing
MUTED = "#6b7280"  # readable on light and dark backgrounds
ACCENTS = {"ok": "#15803d", "warn": "#b45309", "err": "#b91c1c", "info": MUTED, "": MUTED}

CSS = """
:root { --c-bg: #f4f5f7; --c-card: #ffffff; --c-border: #e3e5e8; --c-muted: #6b7280; --c-text: #111827; }
html.wa-dark { --c-bg: #0f1115; --c-card: #181b21; --c-border: #2a2e36; --c-muted: #9aa1ad; --c-text: #e6e8eb; }
body, #app-placeholder, main.toga.window, .toga.scrollcontainer { background: var(--c-bg) !important; color: var(--c-text); }
.toga-scroll-content { display: flex !important; justify-content: center; width: 100% !important; }
.c-root { width: 100%; max-width: 680px; min-width: 0; margin: 0 !important; padding: 14px 14px 40px !important;
          flex: 0 1 680px !important; }
.toga.container { min-width: 0; }
.toga.label, .toga.text { white-space: pre-wrap !important; line-height: 1.45 !important; overflow-wrap: anywhere;
                          min-width: 0; }
.toga.textinput, .toga.passwordinput, .toga.selection, .toga.multilinetextinput {
    width: 100% !important; align-self: stretch !important; }
.toga.selection, .toga.multilinetextinput { display: block !important; }
.c-card { background: var(--c-card); border: 1px solid var(--c-border); border-radius: 14px;
          padding: 14px 16px !important; box-shadow: 0 1px 2px rgba(0,0,0,.04); }
.c-title { font-size: 1.5rem !important; font-weight: 700 !important; letter-spacing: -0.01em; }
.c-h2 { font-size: 1.05rem !important; font-weight: 650 !important; }
.c-muted { color: var(--c-muted) !important; font-size: .92em; }
.c-mono { font-family: var(--wa-font-family-code, monospace) !important; font-size: .85em; word-break: break-all; }
.c-pill { border-radius: 999px; padding: 3px 10px !important; font-size: .82em; font-weight: 600 !important;
          white-space: nowrap !important; align-self: center; }
.c-pill.ok { background: #dcfce7; color: #166534 !important; }
.c-pill.warn { background: #fef3c7; color: #92400e !important; }
.c-pill.err { background: #fee2e2; color: #991b1b !important; }
html.wa-dark .c-pill.ok { background: #14532d; color: #bbf7d0 !important; }
html.wa-dark .c-pill.warn { background: #78350f; color: #fde68a !important; }
html.wa-dark .c-pill.err { background: #7f1d1d; color: #fecaca !important; }
.c-avatar { width: 40px; height: 40px; border-radius: 50%; display: flex !important; align-items: center;
            justify-content: center; background: var(--wa-color-brand-50, #0b6bcb); color: #fff !important;
            font-weight: 700 !important; flex: 0 0 auto !important; }
.c-avatar.big { width: 56px; height: 56px; font-size: 1.5rem; }
.c-nav { gap: 4px; background: var(--c-card); border: 1px solid var(--c-border); border-radius: 12px; padding: 4px !important; }
.c-nav wa-button { flex: 1 1 0 !important; margin: 0 !important; }
.c-nav wa-button::part(base) { padding: 0 4px; }
.c-status:empty { display: none; }
.c-status { border-radius: 10px; padding: 8px 12px !important; }
.c-status.err { background: #fee2e2; color: #991b1b !important; }
.c-status.info { color: var(--c-muted) !important; }
html.wa-dark .c-status.err { background: #7f1d1d; color: #fecaca !important; }
.c-post-text { font-size: 1.02rem; }
html.wa-dark header.toga, html.wa-dark header.toga a, html.wa-dark header.toga .menu { color: #fff !important; }
.c-sep { border-top: 1px solid var(--c-border); }
.c-pic img { max-width: 100%; max-height: 520px; border-radius: 10px; display: block; margin-top: 6px; }
.c-rail { gap: 4px; overflow-x: auto; }
.c-space wa-button::part(base), wa-button.c-space::part(base) { width: 40px; min-width: 40px; height: 40px;
  border-radius: 12px; padding: 0; font-weight: 700; }
wa-button.c-space.c0::part(base) { background: #2563eb; color: #fff; }
wa-button.c-space.c1::part(base) { background: #16a34a; color: #fff; }
wa-button.c-space.c2::part(base) { background: #d97706; color: #fff; }
wa-button.c-space.c3::part(base) { background: #dc2626; color: #fff; }
wa-button.c-space.c4::part(base) { background: #7c3aed; color: #fff; }
wa-button.c-space.c5::part(base) { background: #0891b2; color: #fff; }
wa-button.c-space.c6::part(base) { background: #db2777; color: #fff; }
wa-button.c-space.c7::part(base) { background: #4b5563; color: #fff; }
wa-button.c-space[variant=brand]::part(base) { box-shadow: 0 0 0 2px var(--c-bg, #fff), 0 0 0 4px #2563eb;
  border-radius: 9px; }
.c-pic.zoom img { cursor: zoom-in; }
.c-zoom { position: fixed; inset: 0; z-index: 1000; background: rgba(0,0,0,.88); display: flex;
  align-items: center; justify-content: center; cursor: zoom-out; }
.c-zoom img { max-width: 96vw; max-height: 94vh; object-fit: contain; border-radius: 6px; }
.c-pic.avatar img { width: 40px; height: 40px; border-radius: 50%; object-fit: cover; margin: 0; }
.c-pic.avatar.big img { width: 56px; height: 56px; }
.c-quote { border: 1px solid var(--c-border); border-radius: 10px; padding: 8px 10px !important; margin-top: 6px; }
.c-actions wa-button::part(base) { padding: 0 6px; }
.c-repost-note { color: var(--c-muted) !important; font-size: .88em; }
.c-gone { color: var(--c-muted) !important; font-style: italic; }
.c-grow { flex: 1 1 0 !important; min-width: 0 !important; }
"""


class Text(toga.Label):
    """A label whose text is shown literally (escaped on the web)."""

    def __init__(self, text="", *classes, style=None, **kw):
        super().__init__("", style=style, **kw)
        self.text = text
        add_class(self, *classes)

    @property
    def text(self) -> str:
        return getattr(self, "_raw", "")

    @text.setter
    def text(self, value):
        self._raw = "" if value is None else str(value)
        toga.Label.text.fset(self, html.escape(self._raw) if WEB else self._raw)


def add_class(widget, *names):
    """CSS classes (web only; elsewhere the Pack style carries the look)."""
    if WEB and names:
        widget._impl.native.classList.add(*names)


def set_class(widget, name: str, choices=("ok", "warn", "err", "info")):
    if WEB:
        cl = widget._impl.native.classList
        cl.remove(*choices)
        if name:
            cl.add(name)


# --- building blocks ------------------------------------------------------------------------


def col(*children, **style):
    box = toga.Box(children=[c for c in children if c is not None], style=Pack(direction="column", **style))
    if style.get("flex"):  # a column that takes the row's free space may also shrink: its text wraps
        add_class(box, "c-grow")
    return box


def row(*children, **style):
    return toga.Box(children=[c for c in children if c is not None], style=Pack(direction="row", **style))


def card(*children, **style):
    box = col(*children, **{"margin_bottom": 12, **style})
    add_class(box, "c-card")
    return box


def title(text):
    return Text(text, "c-title", style=Pack(font_size=20, font_weight="bold", margin_bottom=4))


def h2(text):
    return Text(text, "c-h2", style=Pack(font_size=14, font_weight="bold", margin_bottom=6))


def muted(text, **style):
    return Text(text, "c-muted", style=Pack(color=MUTED, **style))


def mono(text, **style):
    return Text(text, "c-mono", style=Pack(font_family="monospace", **style))


def hint(text):
    return muted(text, margin_top=3)


def field(label, widget, help_text: str | None = None):
    return col(Text(label, style=Pack(margin_bottom=3, font_weight="bold")), widget,
               hint(help_text) if help_text else None, margin_bottom=10)


def spacer():
    return toga.Box(style=Pack(flex=1))


def button(label, on_press, kind: str = "default", **style):
    """kind: primary (the screen's main action), danger, quiet, default.
    The label is shown literally: toga-web sets a button's text as HTML,
    and labels can carry other people's names (“replying to <name>”)."""
    b = toga.Button(html.escape(label) if WEB else label, on_press=on_press, style=Pack(**style))
    if WEB:
        n = b._impl.native
        if kind == "primary":
            n.setAttribute("variant", "brand")
            n.setAttribute("appearance", "accent")
        elif kind == "danger":
            n.setAttribute("variant", "danger")
            n.setAttribute("appearance", "outlined")
        elif kind == "quiet":
            n.setAttribute("appearance", "plain")
            n.setAttribute("size", "small")
    return b


def avatar(name: str, big: bool = False):
    letter = (name.strip()[:1] or "?").upper()
    a = Text(letter, "c-avatar", *(["big"] if big else []),
             style=Pack(font_weight="bold", font_size=20 if big else 15, width=56 if big else 40,
                        text_align="center", margin_right=10))
    return a


_ZOOM_JS = """window.coulombZoom = function (img) {
  var o = document.createElement('div'); o.className = 'c-zoom';
  var big = document.createElement('img'); big.src = img.src; big.alt = img.alt; o.appendChild(big);
  function close() { o.remove(); document.removeEventListener('keydown', key); }
  function key(e) { if (e.key === 'Escape') close(); }
  o.addEventListener('click', close); document.addEventListener('keydown', key);
  document.body.appendChild(o);
};"""


def picture(data: bytes, alt: str = "", avatar_size: int | None = None, max_width: int = 480, on_zoom=None):
    """An image from bytes (a post's image or an avatar). Its type comes from
    the bytes: anything that isn't PNG, JPEG, GIF or WebP isn't shown.
    `on_zoom(data, alt)`: called when it's tapped (shown large); in a
    browser it opens over the page by itself."""
    from microblog.media import sniff

    mime = sniff(data)
    if mime is None:
        return None
    if WEB:
        import base64

        import js  # type: ignore[import-not-found]

        box = toga.Box(style=Pack(margin_right=10 if avatar_size else 0))
        add_class(box, "c-pic", *(["avatar"] if avatar_size else []), *(["big"] if (avatar_size or 0) > 40 else []))
        img = js.document.createElement("img")
        img.src = f"data:{mime};base64,{base64.b64encode(data).decode()}"
        img.alt = alt  # a property: text, never markup
        if on_zoom is not None:
            if not getattr(js.window, "coulombZoom", None):
                js.eval(_ZOOM_JS)
            add_class(box, "zoom")
            img.setAttribute("onclick", "coulombZoom(this)")
        box._impl.native.appendChild(img)
        return box
    try:
        image = toga.Image(src=data)
    except Exception:  # noqa: BLE001 -- a backend that can't decode it: leave it out
        return None
    if avatar_size:
        return toga.ImageView(image, style=Pack(width=avatar_size, height=avatar_size, margin_right=10))
    w, h = image.size
    scale = min(1.0, max_width / w) if w else 1.0
    size = (int(w * scale), int(h * scale))
    if on_zoom is not None:
        tap = tappable(image, size, lambda: on_zoom(data, alt))
        if tap is not None:
            tap.style.margin_top = 6
            return tap
    return toga.ImageView(image, style=Pack(width=size[0], height=size[1], margin_top=6))


def tappable(image, size: tuple[int, int], on_tap):
    """The image drawn on a canvas that answers a tap (None: a backend
    whose canvas can't draw images; an ImageView takes its place)."""
    try:
        canvas = toga.Canvas(style=Pack(width=size[0], height=size[1]), on_press=lambda w, x, y, **kw: on_tap())
        canvas.draw_image(image, 0, 0, size[0], size[1])
        return canvas
    except Exception:  # noqa: BLE001 -- (no draw_image on this backend)
        return None


def pick_images(on_picked):
    """Browser: ask for image files (from a click handler: a file input needs
    the user's gesture). Calls on_picked([(name, bytes)])."""
    import js  # type: ignore[import-not-found]
    from pyodide.ffi import create_proxy  # type: ignore[import-not-found]

    inp = js.document.createElement("input")
    inp.type = "file"
    inp.accept = "image/png,image/jpeg,image/gif,image/webp"
    inp.multiple = True

    async def changed(_e):
        files = []
        for i in range(inp.files.length):
            f = inp.files.item(i)
            buf = await f.arrayBuffer()
            files.append((str(f.name), bytes(js.Uint8Array.new(buf).to_py())))
        proxy.destroy()
        on_picked(files)

    proxy = create_proxy(changed)
    inp.addEventListener("change", proxy)
    inp.click()


def switch(label: str, value: bool = False, **kw):
    """A Switch whose label is shown literally (toga-web sets it as HTML)."""
    return toga.Switch(html.escape(label) if WEB else label, value=value, **kw)


def pill(text="", kind=""):
    p = Text(text, "c-pill", style=Pack(font_weight="bold", color=ACCENTS.get(kind, MUTED)))
    set_class(p, kind)
    return p


def set_pill(p, text, kind):
    p.text = text
    p.style.color = ACCENTS.get(kind, MUTED)
    set_class(p, kind)


def initials(name: str) -> str:
    """A circle's square: the first letters of its first two words (an emoji as it is)."""
    words = name.split()
    if not words:
        return "?"
    if not words[0][0].isalnum():
        return words[0][0]
    return "".join(w[0] for w in words[:2] if w[0].isalnum()).upper()


def selection(items: list[str], on_change=None):
    """A Selection showing its first item (a new wa-select shows nothing
    until it's given a value)."""
    s = toga.Selection(items=items)
    s.value = items[0]
    if WEB:  # read when the element connects (a value set before that can be dropped)
        s._impl.native.setAttribute("value", "0")
    s.on_change = on_change
    return s


def text_area(rows: int = 3, **kw):
    """Multi-line input (a wa-textarea on the web, see `install`)."""
    return toga.MultilineTextInput(style=Pack(height=24 * rows + 16), **kw)


# --- the web backend ------------------------------------------------------------------------


def install():
    """Browser only: add the stylesheet, follow the system's dark mode, and
    give toga-web the multi-line input it lacks."""
    if not WEB:
        return
    import js  # type: ignore[import-not-found]

    style = js.document.createElement("style")
    style.textContent = CSS
    js.document.head.appendChild(style)
    if js.window.matchMedia("(prefers-color-scheme: dark)").matches:
        js.document.documentElement.classList.add("wa-dark")
    _install_textarea()


def _install_textarea():
    from toga.platform import get_factory
    from toga_web.widgets.textinput import TextInput  # type: ignore[import-not-found]

    class MultilineTextInput(TextInput):
        def create(self):
            self.native = self._create_native_widget("wa-textarea")
            self.native.setAttribute("resize", "auto")
            self.native.setAttribute("rows", "3")

        def get_placeholder(self):
            return self.native.placeholder or ""

        def set_readonly(self, value):
            if value:
                self.native.setAttribute("readonly", "")
            else:
                self.native.removeAttribute("readonly")

        def get_readonly(self):
            return self.native.hasAttribute("readonly")

        def set_value(self, value):
            self.native.value = value

        def scroll_to_bottom(self):
            pass

        def scroll_to_top(self):
            pass

    factory = get_factory()
    try:
        factory.MultilineTextInput  # noqa: B018 -- a newer toga-web may have its own
    except (NotImplementedError, AttributeError):
        factory.MultilineTextInput = MultilineTextInput
