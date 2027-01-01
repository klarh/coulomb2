"""The webmention receiver (`--roles webmention`, design C.AP.4): replies,
likes, reposts and mentions of the sites this server hosts, sent by other
sites (and by services such as Brid.gy, which turns Mastodon and Bluesky
replies into webmentions).

    POST /wm/<site>                 source=…&target=…   (W3C Webmention)
    GET  /wm/<site>/status/<id>     how one sent here went: queued, accepted, deleted, rejected
    GET  /wm/<site>/mentions.jf2    ?since=&sort-dir=up|down&per-page=&target=

The feed is the same jf2 webmention.io answers, so an account's app reads
either receiver alike (`microblog.fediverse`). An account chooses this one in
its settings (its pages then name it), and its server turns the receiver on
for its site (`enable`); for any other site here it answers 404, and turning
it off drops what was kept.

A webmention is answered at once (201, with its status page in Location) and checked after,
on the receiver's own few threads (LOOKUP_THREADS, at most PENDING_MAX waiting in a process),
so a slow or hostile source holds one of those, never a request's. The same one sent again
while it waits is the one waiting. Checking: the source is fetched (https, a
public address checked on the connection, at most 3 redirects, each checked
again, 1 MB), it must link to the target (or, plain text, name its address:
a mention), and its microformats (h-entry) say what it is: a reply, like, repost, bookmark or mention, by whom, its text.
Sent again, it's checked again: changed, it's updated; gone (404/410), it's
deleted. Only the plain text is kept (capped), never markup or pictures.

What it costs: per site at most WM_MAX items for WM_TTL_MS (oldest dropped
first); per site WM_HOUR webmentions an hour, and WM_SOURCE_HOUR from one
source host, so a site can't be made to fetch without end. Items aren't
counted toward the site's storage: they're other people's (design C.Q.2).
The feed is public: it holds what the sources publish themselves. A suspended account's site gets none."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import threading
import urllib.parse
from datetime import UTC, datetime
from html.parser import HTMLParser

from .services import Service

log = logging.getLogger("coulomb.webmention")
from .transport import FetchError, public_fetch

KIND = "webmention"
NS = "wm"
WM_MAX = 5000
WM_TTL_MS = 365 * 86_400_000
WM_HOUR, WM_SOURCE_HOUR = 120, 30
PAGE_MAX = 100
SOURCE_MAX = 1_000_000
TEXT_MAX = 2000
URL_MAX = 2000
REDIRECTS = 3
PROPS = ("in-reply-to", "like-of", "repost-of", "bookmark-of")  # (what a source says it is, of the target)
HOUR_MS = 3_600_000
LOOKUP_THREADS = 2  # sources checked at once (per process)
PENDING_MAX = 200  # webmentions waiting to be checked, per process: more are answered 503
STATUS_TTL_MS = 86_400_000  # a webmention's status page is kept a day
JF2 = {"Content-Type": "application/jf2feed+json; charset=utf-8", "Cache-Control": "no-cache",
       "Access-Control-Allow-Origin": "*"}
TEXT = {"Content-Type": "text/plain; charset=utf-8", "Access-Control-Allow-Origin": "*"}


# --- microformats2, as much as a receiver needs ----------------------------------------------

class _Node:
    __slots__ = ("attrs", "children", "classes", "tag", "text")

    def __init__(self, tag: str, attrs: dict):
        self.tag, self.attrs, self.children, self.text = tag, attrs, [], []
        self.classes = (attrs.get("class") or "").split()

    def all_text(self) -> str:
        out = []

        def walk(n):
            for c in n.children:
                if isinstance(c, str):
                    out.append(c)
                elif c.tag not in ("script", "style", "template"):
                    walk(c)
                    if c.tag in ("p", "br", "div", "li", "blockquote"):
                        out.append("\n")
        walk(self)
        return "\n".join(" ".join(line.split()) for line in "".join(out).split("\n")).strip()


_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


class _Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("#root", {})
        self.stack = [self.root]
        self.links: list[str] = []

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in attrs}
        n = _Node(tag, a)
        self.stack[-1].children.append(n)
        for k in ("href", "src"):
            if a.get(k):
                self.links.append(a[k])
        if tag not in _VOID and len(self.stack) < 200:
            self.stack.append(n)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID and self.stack[-1].tag == tag:
            self.stack.pop()

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def _is_mf(n: _Node) -> bool:
    return any(c.startswith("h-") for c in n.classes)


def _find(n: _Node, cls: str) -> _Node | None:
    for c in n.children:
        if isinstance(c, _Node):
            if cls in c.classes:
                return c
            got = _find(c, cls)
            if got is not None:
                return got
    return None


def _props(n: _Node) -> dict[str, list[_Node]]:
    """A microformat's own properties: {"u-url": [nodes]...}, not those of the microformats
    nested in it (but a nested one that is a property, e.g. "p-author h-card", is listed)."""
    out: dict[str, list[_Node]] = {}

    def walk(x):
        for c in x.children:
            if not isinstance(c, _Node):
                continue
            for k in c.classes:
                if k[:2] in ("p-", "u-", "e-") or k.startswith("dt-"):
                    out.setdefault(k, []).append(c)
            if not _is_mf(c):
                walk(c)
    walk(n)
    return out


def _u(n: _Node, base: str) -> str | None:
    """A u- property's value: the element's own address, else a u-url inside it, else its text."""
    for k in ("href", "src"):
        if n.attrs.get(k):
            return urllib.parse.urljoin(base, n.attrs[k])
    if _is_mf(n):
        inner = _props(n).get("u-url")
        if inner:
            return _u(inner[0], base)
    t = n.all_text()
    return urllib.parse.urljoin(base, t) if t.startswith(("http://", "https://", "/")) else None


def _same(a: str | None, b: str) -> bool:
    def norm(u):
        u = u.split("#", 1)[0]
        return u.removesuffix("/")
    return a is not None and norm(a) == norm(b)


_HTML_RE = re.compile(r"<\s*(?:!doctype|html|head|body|a|p|div|span|article|meta|link)\b", re.IGNORECASE)
_TEXT_URL_RE = re.compile(r"https?://[^\s<>\"']+")


def parse_text(text: str, source: str, target: str) -> dict | None:
    """A plain-text source (not HTML): a mention if the target's address is in it, as
    the Webmention spec suggests for plain text; else None."""
    if _HTML_RE.search(text[:4096]):
        return None
    for u in _TEXT_URL_RE.findall(text):
        if _same(u.rstrip(".,;:!?)]}"), target):
            return {"type": "entry", "url": source, "wm-property": "mention-of",
                    "author": {"type": "card", "name": ""}, "content": {"text": ""}}
    return None


def parse(html: str, source: str, target: str) -> dict | None:
    """What the source page says about the target: a jf2 entry (without the wm- fields),
    or None if it doesn't link to the target at all."""
    t = _Tree()
    try:
        t.feed(html)
        t.close()
    except (ValueError, AssertionError):
        return None
    if not any(_same(urllib.parse.urljoin(source, h), target) for h in t.links):
        return None
    entry = _find(t.root, "h-entry")
    prop = "mention-of"
    out: dict = {"type": "entry", "url": source}
    if entry is None:
        return {**out, "wm-property": prop, "author": {"type": "card", "name": ""}, "content": {"text": ""}}
    p = _props(entry)
    for name in PROPS:
        if any(_same(_u(n, source), target) for n in p.get("u-" + name, [])):
            prop = name
            out[name] = target
            break
    if p.get("u-url"):
        out["url"] = _u(p["u-url"][0], source) or source
    out["author"] = _author(p, t.root, source)
    body = (p.get("e-content") or p.get("p-content") or ([] if prop in ("like-of", "repost-of")
                                                        else p.get("p-name") or []))
    out["content"] = {"text": body[0].all_text()[:TEXT_MAX] if body else ""}
    for d in p.get("dt-published", [])[:1]:
        out["published"] = (d.attrs.get("datetime") or d.all_text())[:40]
    out["wm-property"] = prop
    return out


def _card_of(a: _Node, source: str) -> dict:
    """An author: an h-card's name and address, or a plain element's text and link."""
    author = {"type": "card", "name": ""}
    if _is_mf(a):
        ap = _props(a)
        author["name"] = (ap["p-name"][0].all_text() if ap.get("p-name") else a.all_text())[:200]
        if ap.get("u-url"):
            author["url"] = _u(ap["u-url"][0], source)
        elif a.attrs.get("href"):
            author["url"] = urllib.parse.urljoin(source, a.attrs["href"])
    else:
        author["name"] = a.all_text()[:200]
        if a.attrs.get("href"):
            author["url"] = urllib.parse.urljoin(source, a.attrs["href"])
    return author


def _page_card(n: _Node) -> _Node | None:
    """The page's own h-card: the first one that isn't inside a post (h-entry)."""
    for c in n.children:
        if isinstance(c, _Node):
            if "h-card" in c.classes:
                return c
            if "h-entry" not in c.classes:
                got = _page_card(c)
                if got is not None:
                    return got
    return None


def _author(p: dict, root: _Node, source: str) -> dict:
    """A post's author: its p-author, else the page's own h-card (a personal site often marks
    its owner once, in the header, and not on each post)."""
    a = (p.get("p-author") or [None])[0] or _page_card(root)
    return _card_of(a, source) if a is not None else {"type": "card", "name": ""}


def entry_of(html: str, url: str) -> dict | None:
    """What a page's post (its first h-entry) says, for a card of it: {"name" (a title, when
    it has one apart from its text), "author": {"name", ?"url"}, "text", ?"published", ?"url"
    (its own address)}; None
    if the page marks up no post. Plain text only, as a receiver keeps it."""
    t = _Tree()
    try:
        t.feed(html)
        t.close()
    except (ValueError, AssertionError):
        pass  # (what was read so far still counts)
    entry = _find(t.root, "h-entry")
    if entry is None:
        return None
    p = _props(entry)
    body = p.get("e-content") or p.get("p-content") or []
    text = body[0].all_text()[:TEXT_MAX] if body else ""
    name = p["p-name"][0].all_text()[:200] if p.get("p-name") else ""

    def flat(s):
        return " ".join(s.split())

    if name and flat(text).startswith(flat(name).rstrip("…. ")):  # (a note's name is its text: no title)
        name = ""
    out = {"name": name, "author": _author(p, t.root, url), "text": text}
    if p.get("u-url"):
        out["url"] = _u(p["u-url"][0], url) or ""
    for d in p.get("dt-published", [])[:1]:
        out["published"] = (d.attrs.get("datetime") or d.all_text())[:40]
    return out


# --- the role -----------------------------------------------------------------------------

def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _ms(value: str | None) -> int | None:
    if not value:
        return None
    try:
        d = datetime.fromisoformat(value)
    except ValueError:
        return int(value) if value.isdigit() else None
    return int(d.timestamp() * 1000) if d.tzinfo else None


def _h(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:24]


def fetch_source(url: str) -> tuple[int, bytes]:
    """GET a source anyone named: https, public addresses only (checked on the connection),
    each redirect checked again, at most REDIRECTS of them, SOURCE_MAX bytes."""
    for _ in range(REDIRECTS + 1):
        status, headers, body = public_fetch("GET", url, {"User-Agent": "coulomb-webmention/0.9",
                                                          "Accept": "text/html,*/*;q=0.5"}, None, 10, SOURCE_MAX)
        if status in (301, 302, 303, 307, 308) and headers.get("location"):
            url = urllib.parse.urljoin(url, headers["location"])
            continue
        return status, body
    raise FetchError("too many redirects")


class Webmentions(Service):
    kind = KIND
    public_path = "wm"  # (where it answers: /wm/<site>, not the role's own /webmention/)

    def __init__(self, key, kv=None, clock=None, net=None, fetch=fetch_source, spawn=None):
        super().__init__(key, kv, *([clock] if clock else []), net=net)
        self.fetch = fetch
        self.spawn = spawn  # (runs a check elsewhere: None, the receiver's own threads)
        self.host = None  # (the Host role: which sites are here; set by make_roles)
        self.moderation = None
        self._lock = threading.Lock()
        self._pending: dict[str, str] = {}  # (source and target's hash: its status page's id)
        self._pool = None

    def _run(self, fn):
        if self.spawn is not None:
            return self.spawn(fn)
        with self._lock:
            if self._pool is None:
                from concurrent.futures import ThreadPoolExecutor

                self._pool = ThreadPoolExecutor(LOOKUP_THREADS, thread_name_prefix="webmention")
        self._pool.submit(fn)

    # what a site is, here
    def _site(self, name: str) -> dict | None:
        host = self.host
        if host is None:
            return None
        site = host._site_of_name(name)
        if site is None or self.kv.getc(NS, f"on/{host.resolve(name)}") is None:
            return None
        if self.moderation is not None and site.get("iid") and self.moderation.suspended(site["iid"]):
            return None
        return site

    def enable(self, name: str, on: bool = True):
        """Receive for this site (its account chose this receiver), or stop: what was kept goes."""
        store = self.host.resolve(name) if self.host is not None else name
        if on:
            self.kv.putc(NS, f"on/{store}", True)
            return
        self.kv.delete(NS, f"on/{store}")
        for prefix in (f"i/{name}/", f"s/{name}/", f"t/{name}/", f"st/{name}/"):
            for k, _ in list(self.kv.scan(NS, prefix)):
                self.kv.delete(NS, k)

    def enabled(self, name: str) -> bool:
        return self._site(name) is not None

    def _bases(self, name: str) -> tuple[str, ...]:
        host = self.host
        return tuple(dict.fromkeys((host.site_url(name), f"{host.base_url}s/{name}/")))

    def http(self, method: str, full: str, body: bytes, headers: dict) -> tuple[int, dict, bytes]:
        path, _, query = full.partition("?")
        rest = path[len("/wm/"):].strip("/").split("/")
        if method == "OPTIONS":
            return 204, {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, POST"}, b""
        name = rest[0] if rest else ""
        if not name or self._site(name) is None:
            return 404, TEXT, b"No such site here."
        if len(rest) == 1 and method == "POST":
            form = dict(urllib.parse.parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True))
            status, msg, sid = self.accept(name, form.get("source", ""), form.get("target", ""))
            where = {"Location": f"{self.host.base_url if self.host else '/'}wm/{name}/status/{sid}"} if sid else {}
            return status, {**TEXT, **where}, msg.encode()
        if len(rest) == 3 and rest[1] == "status" and method in ("GET", "HEAD"):
            st = self.kv.getc(NS, f"st/{name}/{rest[2]}")
            if st is None:
                return 404, TEXT, b"No such webmention here."
            out = json.dumps(st, separators=(",", ":")).encode()
            return 200, {**JF2, "Content-Type": "application/json"}, out if method == "GET" else b""
        if len(rest) == 1 and method in ("GET", "HEAD"):
            return 200, TEXT, b"This is a webmention receiver: POST source and target here."
        if len(rest) == 2 and rest[1] == "mentions.jf2" and method in ("GET", "HEAD"):
            q = dict(urllib.parse.parse_qsl(query))
            out = json.dumps(self.feed(name, q), ensure_ascii=False, separators=(",", ":")).encode()
            return 200, JF2, out if method == "GET" else b""
        return 405, TEXT, b""

    def _limited(self, name: str, source: str) -> bool:
        hour = self.clock() // HOUR_MS
        host = urllib.parse.urlsplit(source).hostname or ""
        for key, most in ((f"{name}/{hour}", WM_HOUR), (f"{name}/{hour}/{_h(host)}", WM_SOURCE_HOUR)):
            n = self.kv.getc(NS + ".rate", key, 0)
            if n >= most:
                return True
            self.kv.putc(NS + ".rate", key, n + 1, 2 * HOUR_MS)
        return False

    def accept(self, name: str, source: str, target: str) -> tuple[int, str, str | None]:
        """One webmention as sent: what can be told at once is (a bad address, too many), else it's
        queued to be checked (`receive`) and answered 201 with its id, whose status page says how
        it went. (status, message, id). The id is random, so only its sender can find its page: one
        made from the addresses would tell anyone whether a given site's mention was turned away."""
        status, msg = self._first(name, source, target)
        if status:
            return status, msg, None
        key = _h(name, source, target)
        with self._lock:
            if key in self._pending:
                return 201, "queued", self._pending[key]
            if len(self._pending) >= PENDING_MAX:
                return 503, "too many webmentions waiting: try again later", None
            sid = self._pending[key] = secrets.token_urlsafe(16)
        if self._limited(name, source):
            with self._lock:
                self._pending.pop(key, None)
            return 429, "too many webmentions for this site just now", None
        self._status(name, sid, source, target, "queued", "")

        def check():
            try:
                code, said = self._check(name, source, target)
                self._status(name, sid, source, target,
                             "accepted" if code == 202 else "deleted" if said.startswith("deleted") else "rejected",
                             said)
            except Exception:  # (a check that broke: the log has why, its page only that)
                log.exception("checking a webmention for %s from %s", name, source)
                self._status(name, sid, source, target, "rejected", "couldn't check it")
            finally:
                with self._lock:
                    self._pending.pop(key, None)

        self._run(check)
        return 201, "queued", sid

    def _status(self, name: str, sid: str, source: str, target: str, state: str, said: str):
        self.kv.putc(NS, f"st/{name}/{sid}", {"status": state, "summary": said, "source": source, "target": target},
                     STATUS_TTL_MS)

    def _first(self, name: str, source: str, target: str) -> tuple[int, str]:
        """What's wrong with a webmention before fetching anything: (status, message), or (0, "")."""
        if self._site(name) is None:
            return 404, "no such site here"
        if not all(isinstance(u, str) and u.startswith(("https://", "http://")) and len(u) <= URL_MAX
                   and not any(c.isspace() for c in u) for u in (source, target)):
            return 400, "source and target: http(s) addresses"
        if _same(source, target):
            return 400, "source and target are the same"
        if not target.startswith(self._bases(name)):
            return 400, "target isn't a page of this site"
        if not source.startswith("https://"):
            return 400, "only https sources are checked here"
        return 0, ""

    def receive(self, name: str, source: str, target: str) -> tuple[int, str]:
        """One webmention checked now, while the caller waits: kept (or updated, or deleted).
        (status, message). What a POST does is `accept`: checked after, on the receiver's threads."""
        status, msg = self._first(name, source, target)
        if status:
            return status, msg
        if self._limited(name, source):
            return 429, "too many webmentions for this site just now"
        return self._check(name, source, target)

    def _check(self, name: str, source: str, target: str) -> tuple[int, str]:
        if self._site(name) is None:  # (turned off while it waited)
            return 404, "no such site here"
        sid = _h(source, target)
        try:
            status, body = self.fetch(source)
        except FetchError as e:
            return 400, f"couldn't fetch the source: {e}"[:300]
        if status in (404, 410):
            gone = self._drop(name, sid)
            return 200, "deleted" if gone else "the source is gone"
        if status != 200:
            return 400, f"the source answered {status}"
        text = body.decode("utf-8", "replace")
        entry = parse(text, source, target) or parse_text(text, source, target)
        if entry is None:
            gone = self._drop(name, sid)
            return (200, "deleted: the source no longer links to the target") if gone else \
                (400, "the source doesn't link to the target")
        self._keep(name, sid, source, target, entry)
        return 202, "accepted"

    def _keys(self, name: str, sid: str, target: str, at: int) -> tuple[str, str, str]:
        item = f"i/{name}/{at:013d}.{sid}"
        return item, f"s/{name}/{sid}", f"t/{name}/{_h(target)}/{at:013d}.{sid}"

    def _drop(self, name: str, sid: str) -> bool:
        key = self.kv.getc(NS, f"s/{name}/{sid}")
        if key is None:
            return False
        item = self.kv.getc(NS, key)
        self.kv.delete(NS, key)
        self.kv.delete(NS, f"s/{name}/{sid}")
        if item is not None:
            self.kv.delete(NS, self._keys(name, sid, item["wm-target"], int(key.split("/")[-1].split(".")[0]))[2])
        return True

    def _keep(self, name: str, sid: str, source: str, target: str, entry: dict):
        self._drop(name, sid)  # (sent again: the new one replaces it, newest in the feed)
        if self.kv.count(NS, f"i/{name}/") >= WM_MAX:
            for old, v in self.kv.scanc(NS, f"i/{name}/", limit=max(1, WM_MAX // 100)):
                self._drop(name, v["wm-id"])
        now = self.clock()
        item_key, by_source, by_target = self._keys(name, sid, target, now)
        item = {**entry, "wm-id": sid, "wm-source": source, "wm-target": target, "wm-received": _iso(now),
                "wm-private": False}
        self.kv.putc(NS, item_key, item, WM_TTL_MS)
        self.kv.putc(NS, by_source, item_key, WM_TTL_MS)
        self.kv.putc(NS, by_target, item_key, WM_TTL_MS)

    def feed(self, name: str, q: dict) -> dict:
        """jf2: {"type": "feed", "name", "children": [entries]}, as webmention.io answers."""
        try:
            n = max(1, min(PAGE_MAX, int(q.get("per-page") or 20)))
        except ValueError:
            n = 20
        up = q.get("sort-dir") == "up"
        since = _ms(q.get("since"))
        target = q.get("target")
        if target:
            keys = [k.split("/", 3)[3] for k, _ in self.kv.scanc(NS, f"t/{name}/{_h(target)}/")]
            keys = [f"i/{name}/{k}" for k in keys]
        else:
            keys = [k for k, _ in self.kv.scanc(NS, f"i/{name}/",
                                                after=f"i/{name}/{since:013d}" if since is not None else None)]
        if since is not None:
            keys = [k for k in keys if int(k.rsplit("/", 1)[1].split(".")[0]) >= since]
        keys.sort(reverse=not up)
        out = []
        for k in keys[:n]:
            v = self.kv.getc(NS, k)
            if v is not None:
                out.append(v)
        return {"type": "feed", "name": "Webmentions", "children": out}
