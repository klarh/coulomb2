"""What the server's operator says: short texts on some of its pages ([text] in the config
file) and pages of its own (a folder of Markdown files), in the Markdown posts are written in
(microblog.text: escaped, never HTML of its own). None of it is there unless it's set: a page
without one shows nothing in its place.

The pages: every .md file in the folder, at /app/about/<name>, and linked from every page's
footer (with the footer text, if any). A number in front orders them and is left out of the
name: "01-About.md", "02-Terms-of-use.md" are "About" and "Terms of use", at /app/about/about
and /app/about/terms-of-use. Pages without one come after, about, rules, terms, privacy and
contact first. A file changed (or the folder) is read again (its time), so a deployment can
update them without a restart.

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
USUAL = ("about", "rules", "terms", "privacy", "contact")  # (unnumbered pages: these first)
_FILE = re.compile(r"^(?:(\d+)[-_. ]+)?([A-Za-z0-9][A-Za-z0-9 _-]*)\.md$")
_HERE = re.compile(r"\]\(/(?!/)")


def _title(name: str) -> str:
    t = re.sub(r"[-_ ]+", " ", name).strip()
    return t[:1].upper() + t[1:] if t == t.lower() else t


def _slug(name: str) -> str:
    return re.sub(r"[-_ ]+", "-", name.strip().lower()).strip("-")


class ServerText:
    def __init__(self, public_url: str, texts: dict | None = None, pages: str | Path | None = None):
        unknown = set(texts or ()) - set(TEXTS)
        if unknown:
            raise ValueError(f"no such text: {', '.join(sorted(unknown))} (texts: {', '.join(TEXTS)})")
        self.base = public_url.rstrip("/") + "/"
        self.texts = {k: self.render(v) for k, v in (texts or {}).items() if isinstance(v, str) and v.strip()}
        self.dir = Path(pages) if pages else None
        self._read: dict[str, tuple[float, str]] = {}
        self._listed: tuple[float, dict[str, tuple[str, Path]]] | None = None  # (folder's time, its pages)

    def render(self, md: str) -> str:
        md = _HERE.sub("](" + self.base, md)
        return render_text(md, at_href=lambda h: self.base + "@" + urllib.parse.quote(h, safe="@."),
                           features=("headings",))

    def html(self, key: str, cls: str = "server-text") -> str:
        """The text for `key` (TEXTS), drawn, in its box; "" when it isn't set."""
        got = self.texts.get(key)
        return f"<div class='{cls} text'>{got}</div>" if got else ""

    # --- the server's own pages -------------------------------------------------------------

    def _listing(self) -> dict[str, tuple[str, Path]]:
        """{name: (title, file)} of the folder's pages, in order (the module's doc)."""
        if self.dir is None:
            return {}
        try:
            at = self.dir.stat().st_mtime
        except OSError:
            return {}
        if self._listed is None or self._listed[0] != at:
            found = []
            for f in self.dir.iterdir():
                m = _FILE.match(f.name)
                if m and f.is_file() and _slug(m.group(2)):
                    n, name = m.group(1), m.group(2)
                    slug = _slug(name)
                    order = (0, int(n), 0, "") if n is not None else \
                        (1, 0, USUAL.index(slug) if slug in USUAL else len(USUAL), slug)
                    found.append((order, f.name, slug, _title(name), f))
            got: dict[str, tuple[str, Path]] = {}
            for *_, slug, title, f in sorted(found, key=lambda x: x[:2]):
                got.setdefault(slug, (title, f))  # (two of a name: the first)
            self._listed = (at, got)
        return self._listed[1]

    def pages(self) -> list[tuple[str, str]]:
        """[(name, title)] of the pages there are, in order."""
        return [(n, t) for n, (t, _f) in self._listing().items()]

    def page(self, name: str) -> tuple[str, str] | None:
        """(title, html) of a page, or None."""
        got = self._listing().get(name)
        if got is None:
            return None
        title, f = got
        try:
            at = f.stat().st_mtime
            if self._read.get(f.name, (None,))[0] != at:
                self._read[f.name] = (at, self.render(f.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError):
            return None
        return title, self._read[f.name][1]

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
