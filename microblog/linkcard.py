"""Link cards (design C.LK): a page's title, site name and short description, read once by
the device that posts about the page and kept on the post (`web_card`, `schema.check_card`),
so readers never fetch it and the page never sees them. On the hosted web app that device is
the server.

The fetch is a webmention source's (`coulomb.webmention`): https only, public addresses
checked on the connection itself, each redirect checked again, a few of them, the body
capped; HTML only. Text only: never a picture (the site's CSP shows only its own). Limited
per account and per site, and kept a day, so the server can't be used to fetch pages at will.
Best effort: any failure means no card, and the post goes out without one."""

from __future__ import annotations

import threading
import time
import urllib.parse
from collections import OrderedDict, deque
from html.parser import HTMLParser

from coulomb.transport import FetchError, public_fetch
from coulomb.webmention import entry_of

from .schema import check_card
from .syndication import canonical_url

PAGE_MAX = 512 * 1024  # bytes read of a page
REDIRECTS = 3
TIMEOUT_S = 5
PER_ACCOUNT = (30, 3600)  # cards fetched for one account, per this many seconds
PER_SITE = (10, 60)  # fetches from one host (every account on this server), per this many seconds
KEEP_S = 86400  # a card is kept this long, by its canonical address
KEEP_MAX = 2000  # cards kept at most
HTML = ("text/html", "application/xhtml+xml")


class _Head(HTMLParser):
    """The <title> and <meta> of a page's head (what's after it is ignored)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, str] = {}
        self.title, self._in_title, self.done = "", False, False
        self.canonical = ""

    def handle_starttag(self, tag, attrs):
        if self.done:
            return
        if tag == "body":
            self.done = True
        elif tag == "title":
            self._in_title = True
        elif tag == "meta":
            a = {k.lower(): v or "" for k, v in attrs}
            key = (a.get("property") or a.get("name") or "").lower()
            if key and "content" in a:
                self.meta.setdefault(key, a["content"])
        elif tag == "link":
            a = {k.lower(): v or "" for k, v in attrs}
            if "canonical" in a.get("rel", "").lower().split() and a.get("href") and not self.canonical:
                self.canonical = a["href"]

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        elif tag == "head":
            self.done = True

    def handle_data(self, data):
        if self._in_title and not self.done:
            self.title += data


def parse(html: str) -> dict | None:
    """A card from a page's HTML: Open Graph first, then Twitter's names, then <title> and the
    plain description (`schema.check_card`: plain text, cut short). A page that marks up a post
    (an h-entry: most IndieWeb sites) adds who wrote it and what it says, which a short note's
    tags rarely do (`webmention.entry_of`): the title is then the post's own, if it has one."""
    return read(html, "")[0]


def read(html: str, url: str) -> tuple[dict | None, str]:
    """(The card, the page's own address): `url` (where it was read, after redirects), or the
    address the page names for itself (its rel=canonical, else its post's u-url) on the same
    site, as a reply or a quote should name it (a feed reader's or a share's link is often
    another form of it). Another site's is never taken: a page can't send replies elsewhere."""
    h = _Head()
    try:
        h.feed(html)
        h.close()
    except (AssertionError, ValueError):  # (HTMLParser on broken markup: what was read so far still counts)
        h.done = True
    m = h.meta
    card = {"title": m.get("og:title") or m.get("twitter:title") or h.title,
            "site": m.get("og:site_name") or m.get("application-name"),
            "description": m.get("og:description") or m.get("twitter:description") or m.get("description")}
    entry = entry_of(html, url) if "h-entry" in html else None
    if entry and (entry["text"] or entry["name"]):
        card.update(title=entry["name"], author=entry["author"].get("name"), text=entry["text"])
    where = canonical_url(url) if url else None
    if where:
        for named in (h.canonical, (entry or {}).get("url")):
            own = canonical_url(urllib.parse.urljoin(url, named)) if named else None
            if own and own.startswith("https://") and \
                    urllib.parse.urlsplit(own).hostname == urllib.parse.urlsplit(where).hostname:
                where = own
                break
    return check_card(card), where or url


def fetch_page(url: str) -> tuple[str, str | None]:
    """(Where it was read, after redirects; the HTML there, or None: not found, not HTML)."""
    for _ in range(REDIRECTS + 1):
        status, headers, body = public_fetch("GET", url, {"User-Agent": "coulomb-linkcard/0.9",
                                                          "Accept": "text/html,application/xhtml+xml"},
                                             None, TIMEOUT_S, PAGE_MAX)
        if status in (301, 302, 303, 307, 308) and headers.get("location"):
            url = urllib.parse.urljoin(url, headers["location"])
            continue
        kind = headers.get("content-type", "").split(";")[0].strip().lower()
        if status != 200 or kind not in HTML:
            return url, None
        charset = "utf-8"
        for part in headers.get("content-type", "").split(";")[1:]:
            k, _, v = part.strip().partition("=")
            if k.lower() == "charset" and v:
                charset = v.strip("\"'")
        try:
            return url, body.decode(charset, "replace")
        except LookupError:
            return url, body.decode("utf-8", "replace")
    raise FetchError("too many redirects")


class Cards:
    """Fetches cards with the limits above (one per server process, shared by its accounts)."""

    def __init__(self, fetch=fetch_page, clock=time.monotonic):
        self.fetch, self.clock = fetch, clock
        self._lock = threading.Lock()
        self._kept: OrderedDict[str, tuple[float, dict | None, str]] = OrderedDict()
        self._times: dict[object, deque] = {}

    def _allow(self, key, limit: tuple[int, int], now: float) -> bool:
        n, per = limit
        q = self._times.setdefault(key, deque())
        while q and q[0] <= now - per:
            q.popleft()
        if len(q) >= n:
            return False
        q.append(now)
        return True

    def card(self, url: str, who: bytes | None = None) -> dict | None:
        """The card for `url` (None: none, or not now), fetched for account `who`."""
        return self._read(url, who)[0]

    def address(self, url: str, who: bytes | None = None) -> str:
        """The address a post about `url` should name: where its link leads (after redirects), or
        the one the page gives itself on the same site (`read`); `url` if that isn't known."""
        return self._read(url, who)[1] or url

    def _read(self, url: str, who: bytes | None) -> tuple[dict | None, str | None]:
        url = canonical_url(url)
        if url is None or not url.startswith("https://"):
            return None, None
        host = urllib.parse.urlsplit(url).hostname or ""
        now = self.clock()
        with self._lock:
            hit = self._kept.get(url)
            if hit is not None and now - hit[0] < KEEP_S:
                return hit[1], hit[2]
            if not self._allow(("site", host), PER_SITE, now):
                return None, None
            if who is not None and not self._allow(("account", who), PER_ACCOUNT, now):
                return None, None
            for k in [k for k in list(self._times) if not self._times[k]]:  # (forget the idle)
                del self._times[k]
        try:
            got = self.fetch(url)
        except Exception:  # noqa: BLE001 -- best effort, also where there's no network to fetch with (Pyodide)
            return None, None
        at, html = got if isinstance(got, tuple) else (url, got)
        card, where = read(html, at) if html else (None, canonical_url(at) or url)
        if not (where or "").startswith("https://"):  # (a redirect to plain http: the address as given)
            where = url
        with self._lock:
            self._kept[url] = (now, card, where)
            self._kept.move_to_end(url)
            while len(self._kept) > KEEP_MAX:
                self._kept.popitem(last=False)
        return card, where


CARDS = Cards()
