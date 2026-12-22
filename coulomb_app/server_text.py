"""What the server's operator says: short texts on some of its pages ([text] in the config
file) and pages of its own (a folder of Markdown files), in the Markdown posts are written in
(microblog.text: escaped, never HTML of its own). None of it is there unless it's set: a page
without one shows nothing in its place.

The pages: about.md, rules.md, terms.md, privacy.md and contact.md, whichever the folder has,
at /app/about/<name>, and linked from every page's footer (with the footer text, if any). A file
changed is read again (its time), so a deployment can update them without a restart.

A link may be to the server's own pages ([the rules](/app/about/rules)): it's made whole (the
server's address) to be drawn.
"""

from __future__ import annotations

import re
import urllib.parse
from pathlib import Path

from microblog.text import render_text

# [text] key -> where it shows
TEXTS = {
    "welcome": "the sign-in page, under the server's name",
    "signup": "the sign-up form",
    "invite": "the sign-in page opened from an invite link",
    "closed": "the sign-in page when sign-up needs an invite (in the sign-up form's place)",
    "moving": "the sign-in page's moving here form",
    "visitors": "the top of Everyone, for those not signed in (--web-public)",
    "banner": "the top of every page",
    "footer": "the foot of every page, after the links to the server's pages",
    "first_run": "the page after signing up",
    "report": "the report form",
    "appeal": "a moderation notice, and the page a suspended account sees",
    "account": "Settings › Moving (renaming, moving away, exporting)",
}
PAGES = (("about", "About"), ("rules", "Rules"), ("terms", "Terms"), ("privacy", "Privacy"),
         ("contact", "Contact"))
_HERE = re.compile(r"\]\(/(?!/)")


class ServerText:
    def __init__(self, public_url: str, texts: dict | None = None, pages: str | Path | None = None):
        unknown = set(texts or ()) - set(TEXTS)
        if unknown:
            raise ValueError(f"no such text: {', '.join(sorted(unknown))} (texts: {', '.join(TEXTS)})")
        self.base = public_url.rstrip("/") + "/"
        self.texts = {k: self.render(v) for k, v in (texts or {}).items() if isinstance(v, str) and v.strip()}
        self.dir = Path(pages) if pages else None
        self._read: dict[str, tuple[float, str]] = {}

    def render(self, md: str) -> str:
        md = _HERE.sub("](" + self.base, md)
        return render_text(md, at_href=lambda h: self.base + "@" + urllib.parse.quote(h, safe="@."),
                           features=("headings",))

    def html(self, key: str, cls: str = "server-text") -> str:
        """The text for `key` (TEXTS), drawn, in its box; "" when it isn't set."""
        got = self.texts.get(key)
        return f"<div class='{cls} text'>{got}</div>" if got else ""

    # --- the server's own pages -------------------------------------------------------------

    def _file(self, name: str) -> Path | None:
        if self.dir is None or name not in dict(PAGES):
            return None
        f = self.dir / f"{name}.md"
        return f if f.is_file() else None

    def pages(self) -> list[tuple[str, str]]:
        """[(name, title)] of the pages there are, in PAGES' order."""
        return [(n, t) for n, t in PAGES if self._file(n) is not None]

    def page(self, name: str) -> tuple[str, str] | None:
        """(title, html) of a page, or None."""
        f = self._file(name)
        if f is None:
            return None
        try:
            at = f.stat().st_mtime
            if name not in self._read or self._read[name][0] != at:
                self._read[name] = (at, self.render(f.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError):
            return None
        return dict(PAGES)[name], self._read[name][1]

    def links(self) -> dict[str, str]:
        """{name: address} of the pages there are (the server's description lists them)."""
        return {n: f"{self.base}app/about/{n}" for n, _ in self.pages()}

    def footer(self) -> str:
        """Every page's foot: links to the server's pages, and the footer text; "" when neither."""
        links = " · ".join(f"<a href=/app/about/{n}>{t}</a>" for n, t in self.pages())
        text = self.texts.get("footer", "")
        if not links and not text:
            return ""
        return "<footer class=server>" + (f"<nav>{links}</nav>" if links else "") + \
            (f"<div class=text>{text}</div>" if text else "") + "</footer>"
