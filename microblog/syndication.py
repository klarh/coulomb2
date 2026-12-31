"""Optional open-web syndication (design C.L.4), each off until the identity
turns it on (`MicroblogApp.set_syndication`):

  * WebSub: the feeds name a hub, and after a publish that changed the feed the
    hub is pinged, so subscribed readers get new posts at once instead of polling.
  * Webmention: pages name a receiver (one the user signs up for, e.g.
    webmention.io: a static site can't receive), and posts notify the pages
    they link to, which can show the post as a reply or mention: each post as its
    author chose when writing it, the setting being only the default. As the W3C
    Recommendation asks of a sender: the endpoint is found in the page's HTTP Link
    header first, then its HTML (the first <link> or <a rel=webmention>, comments
    skipped), resolved against the page's final address after redirects; an edited
    post is sent again to every page it was sent to before, those it no longer links
    to included (so they can take it down), and a deleted one too, once its page
    is gone (it answers 404/410).
  * Receiving: replies, likes and reposts from other sites come back as webmentions to a receiver,
    either this server's own (`coulomb.webmention`) or webmention.io; the app
    reads what it got from the receiver's jf2 feed (`microblog.fediverse`).

Everything here runs after a publish, best effort: a failure is logged and the
post stays sent to everyone else. Only public posts are ever sent."""

from __future__ import annotations

import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict, deque

from coulomb.transport import FetchError, http_fetch, public_fetch

log = logging.getLogger("coulomb.webmention")
LINKS_MAX = 10  # targets notified per post
UA = "coulomb-webmention/0.9"
TIMEOUT_S = 10
PAGE_MAX = 512 * 1024  # bytes of a page read to find its endpoint
REDIRECTS = 3
_REDIRECT = (301, 302, 303, 307, 308)
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_LINK_RE = re.compile(r"<(?:link|a)\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(r'([a-z-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))', re.IGNORECASE)
_URL_RE = re.compile(r"\bhttps?://[^\s<>\"']+[^\s<>\"'.,;:!?)\]]", re.IGNORECASE)


RECEIVERS = ("own", "webmention.io")  # where replies are read from (None: nowhere)
DISPLAY = ("choose", "all")  # which replies from elsewhere my site shows: those I choose, or all but those I hide
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{1,200}")
URL_MAX = 2000


def clean(value: dict | None) -> dict:
    """The settings as stored: {"websub": hub URL, "webmention": receiver URL,
    "mentions": bool (send webmentions to linked pages), "receive": "own" | "webmention.io"
    (where the app reads what came back: absent, nothing is read or shown), "feed": the
    receiver's jf2 feed, "token": its read token (webmention.io's), "display": "choose" (my
    site shows the replies I choose) | "all" (every reply but those I hide)}; what's off is
    left out. The own receiver may be on
    plain http (the account's own server, e.g. on a LAN); everything else is https."""
    value = value or {}
    out = {}
    receive = value.get("receive") if value.get("receive") in RECEIVERS else None
    for k in ("websub", "webmention", "feed"):
        u = value.get(k)
        if isinstance(u, str) and u.strip():
            u = u.strip()
            own = receive == "own" and k in ("webmention", "feed")
            if not (u.startswith("https://") or own and u.startswith("http://")) or len(u) > URL_MAX \
                    or any(c.isspace() for c in u):
                raise ValueError(f"{k}: an https:// URL")
            out[k] = u
    if value.get("mentions"):  # (a "bridgy" left from before is dropped: Bridgy Fed needs a whole domain)
        out["mentions"] = True
    if receive and out.get("feed"):
        out["receive"] = receive
        out["display"] = value.get("display") if value.get("display") in DISPLAY else "choose"
        token = value.get("token")
        if isinstance(token, str) and token.strip():
            if not TOKEN_RE.fullmatch(token.strip()):
                raise ValueError("token: letters, digits, - and _")
            out["token"] = token.strip()
    return out


def webmention_io(domain: str, token: str = "") -> dict:
    """The settings for receiving at webmention.io: its endpoint for the site's domain (as
    it names it once you sign in there), and its feed, read with the account's API token."""
    domain = (domain or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9.-]{1,253}", domain):
        raise ValueError("a domain such as example.com")
    return {"receive": "webmention.io", "webmention": f"https://webmention.io/{domain}/webmention",
            "feed": f"https://webmention.io/api/mentions.jf2?domain={domain}", "token": token}


def own_receiver(server: str, site: str) -> dict:
    """The settings for receiving at this server's own receiver (`coulomb.webmention`)."""
    server = server.rstrip("/") + "/"
    return {"receive": "own", "webmention": f"{server}wm/{site}", "feed": f"{server}wm/{site}/mentions.jf2"}


def web_url(url) -> str | None:
    """A post's address elsewhere (what a reply, like or repost of a web page names), or None."""
    if not isinstance(url, str):
        return None
    url = url.strip()
    if not url.startswith(("https://", "http://")) or len(url) > URL_MAX or any(c.isspace() for c in url):
        return None
    return url


# Query parameters that only say where a click came from, dropped from an address a post is about,
# so posts about one page find each other (design C.LK): a fixed list, and any `utm_*`.
TRACKING = frozenset({"fbclid", "gclid", "dclid", "gbraid", "wbraid", "msclkid", "yclid", "twclid", "ttclid",
                      "li_fat_id", "mc_cid", "mc_eid", "igshid", "_hsenc", "_hsmi", "mkt_tok", "oly_anon_id",
                      "oly_enc_id", "vero_id", "rb_clickid", "s_kwcid"})


def canonical_url(url) -> str | None:
    """`web_url`, the same page always written one way: scheme and host in lower case, no
    default port, no fragment, an empty path as "/", and no tracking parameters (`TRACKING`).
    Everything else stays as it was (a trailing slash or "www." can be another page)."""
    url = web_url(url)
    if url is None:
        return None
    try:
        p = urllib.parse.urlsplit(url)
        port = p.port
    except ValueError:
        return url
    if p.username is not None or p.password is not None or not p.hostname:
        return url.split("#", 1)[0]
    scheme = p.scheme.lower()
    host = p.hostname if ":" not in p.hostname else f"[{p.hostname}]"
    if port is not None and port != {"https": 443, "http": 80}[scheme]:
        host += f":{port}"
    query = "&".join(x for x in p.query.split("&")
                     if x and (k := urllib.parse.unquote_plus(x.split("=", 1)[0]).lower()) not in TRACKING
                     and not k.startswith("utm_"))
    return urllib.parse.urlunsplit((scheme, host, p.path or "/", query, ""))


def form_body(fields: dict) -> bytes:
    return urllib.parse.urlencode(fields).encode()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # (answered as it is: the caller follows it, checked again)


def fetch(method: str, url: str, headers: dict, body: bytes | None, public: bool) -> tuple[int, dict, bytes]:
    """One request, redirects not followed: (status, lower-case headers, at most PAGE_MAX bytes).
    `public` (a server): https only, to public addresses checked on the connection itself, so a
    page can't name an endpoint inside the server's network, not even by a name that resolves
    elsewhere when connecting (`coulomb.transport.public_fetch`). Else (a person's own device)
    http too, anywhere: it's the device's own network."""
    import sys

    if public:
        return public_fetch(method, url, headers, body, TIMEOUT_S, PAGE_MAX)
    if not url.startswith(("https://", "http://")):
        raise FetchError(f"{url}: not an http(s) address")
    if sys.platform == "emscripten":  # (a browser follows redirects itself)
        return http_fetch(method, url, headers, body, TIMEOUT_S)
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=TIMEOUT_S) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read(PAGE_MAX)
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, e.read(PAGE_MAX)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise FetchError(f"{method} {url}: {e}") from e


def _post(url: str, fields: dict, public: bool) -> int:
    status, _, _ = fetch("POST", url, {"Content-Type": "application/x-www-form-urlencoded", "User-Agent": UA},
                         form_body(fields), public)
    return status


def ping_hub(hub: str, topics: list[str], public: bool = False) -> None:
    """WebSub publish ping: the hub fetches the topics and pushes them to subscribers."""
    for t in topics:
        status = _post(hub, {"hub.mode": "publish", "hub.url": t}, public)
        if status >= 300:
            raise FetchError(f"{hub}: HTTP {status}")


def links_in(text: str) -> list[str]:
    """The http(s) links a post's text makes, in order, at most LINKS_MAX."""
    out = list(dict.fromkeys(m.group(0) for m in _URL_RE.finditer(text)))
    return out[:LINKS_MAX]


def _rel_webmention(rel: str) -> bool:
    return "webmention" in rel.lower().split()


_LINK_HEADER_RE = re.compile(r'<([^>]*)>((?:\s*;\s*[A-Za-z0-9*!#$%&+.^_`|~-]+\s*=\s*(?:"[^"]*"|[^;,\s]*))*)')
_PARAM_RE = re.compile(r';\s*([A-Za-z0-9*!#$%&+.^_`|~-]+)\s*=\s*("[^"]*"|[^;,\s]*)')


def endpoint_in(page: str, headers: dict, body: bytes) -> str | None:
    """The webmention endpoint a page names, resolved against `page` (its address after any
    redirects): its HTTP Link header's first, else the first <link> or <a> in its HTML whose rel
    says webmention (an empty href: the page itself). http(s) only."""
    url = None
    for m in _LINK_HEADER_RE.finditer(headers.get("link", "")):
        params = {k.lower(): v.strip('"') for k, v in _PARAM_RE.findall(m.group(2))}
        if _rel_webmention(params.get("rel", "")):
            url = urllib.parse.urljoin(page, m.group(1))
            break
    kind = headers.get("content-type", "text/html").split(";")[0].strip().lower()
    if url is None and kind in ("text/html", "application/xhtml+xml", ""):
        html = _COMMENT_RE.sub("", body[:PAGE_MAX].decode("utf-8", "replace"))
        for tag in _LINK_RE.findall(html):
            attrs = {m.group(1).lower(): next(g for g in m.groups()[1:] if g is not None)
                     for m in _ATTR_RE.finditer(tag)}
            if _rel_webmention(attrs.get("rel", "")) and "href" in attrs:
                url = urllib.parse.urljoin(page, attrs["href"])
                break
    return url if url and url.startswith(("https://", "http://")) else None


def discover(target: str, public: bool = False) -> str | None:
    """A page's webmention endpoint (`endpoint_in`), redirects followed (each checked again),
    or None (none named, the page not there, too many redirects)."""
    url = target
    for _ in range(REDIRECTS + 1):
        status, headers, body = fetch("GET", url, {"User-Agent": UA, "Accept": "text/html,application/xhtml+xml"},
                                      None, public)
        if status in _REDIRECT and headers.get("location"):
            url = urllib.parse.urljoin(url, headers["location"])
            continue
        return endpoint_in(url, headers, body) if 200 <= status < 300 else None
    return None


def send(source: str, target: str, endpoint: str, public: bool = False) -> None:
    status = _post(endpoint, {"source": source, "target": target}, public)
    if not 200 <= status < 300:
        raise FetchError(f"{endpoint}: HTTP {status}")


class Busy(Exception):
    """A lookup held back by its limits: whether the page takes webmentions isn't known now."""


def _spawn(fn):
    """Run `fn` on the lookups' own few threads (inline where there are none: Pyodide)."""
    global _POOL
    try:
        if _POOL is None:
            from concurrent.futures import ThreadPoolExecutor

            _POOL = ThreadPoolExecutor(max_workers=LOOKUP_THREADS, thread_name_prefix="webmention-lookup")
        _POOL.submit(fn)
    except RuntimeError:  # (no threads here, or shutting down)
        fn()


_POOL = None
LOOKUP_THREADS = 4  # (a server's background lookups at once: a slow site holds one, not a request)


class Endpoints:
    """Pages' endpoints, found once and kept a day (one per server process, shared by its
    accounts): the composer says which linked pages take webmentions, and sending then finds
    them here. The composer's lookups are limited per account and per site, as link cards'
    are (`microblog.linkcard`), so the server can't be made to fetch pages at will; they run
    in the background (`takes`), and one that failed isn't tried again for a few minutes
    (sending always tries)."""

    KEEP_S, KEEP_MAX = 86400, 5000
    FAILED_KEEP_S = 300
    PER_ACCOUNT, PER_SITE = (60, 3600), (10, 60)
    PENDING_MAX = 100  # (background lookups waiting at once, server-wide)

    def __init__(self, find=discover, clock=time.monotonic, spawn=None):
        self.find, self.clock = find, clock
        self.spawn = spawn or _spawn
        self._lock = threading.Lock()
        self._kept: OrderedDict[str, tuple[float, str | None, bool]] = OrderedDict()  # (when, endpoint, failed)
        self._times: dict[object, deque] = {}
        self._pending: set[str] = set()

    def _allow(self, key, limit: tuple[int, int], now: float) -> bool:
        n, per = limit
        q = self._times.setdefault(key, deque())
        while q and q[0] <= now - per:
            q.popleft()
        if len(q) >= n:
            return False
        q.append(now)
        return True

    def _known(self, target: str, now: float, failures: bool = True):
        """(Under the lock.) What's kept about `target`: ("ok", endpoint), ("failed", None) (and
        `failures`: a recent failure counts), or None (nothing current)."""
        hit = self._kept.get(target)
        if hit is None:
            return None
        when, got, failed = hit
        if failed:
            return ("failed", None) if failures and now - when < self.FAILED_KEEP_S else None
        return ("ok", got) if now - when < self.KEEP_S else None

    def _charge(self, target: str, who: bytes | None, now: float) -> bool:
        """(Under the lock.) Whether a lookup of `target` is within its site's and account's limits."""
        host = urllib.parse.urlsplit(target).hostname or ""
        ok = self._allow(("site", host), self.PER_SITE, now) and \
            (who is None or self._allow(("account", who), self.PER_ACCOUNT, now))
        for k in [k for k in list(self._times) if not self._times[k]]:
            del self._times[k]
        return ok

    def _look(self, target: str, public: bool) -> str | None:
        """Find `target`'s endpoint now, and keep what came of it (a failure too: FetchError)."""
        now = self.clock()
        try:
            got = self.find(target, public)
        except Exception:
            self._keep(target, (now, None, True))
            raise
        self._keep(target, (now, got, False))
        return got

    def _keep(self, target: str, entry: tuple):
        with self._lock:
            self._kept[target] = entry
            self._kept.move_to_end(target)
            while len(self._kept) > self.KEEP_MAX:
                self._kept.popitem(last=False)

    def endpoint(self, target: str, public: bool, who: bytes | None = None, limited: bool = True,
                 strict: bool = False) -> str | None:
        """`target`'s endpoint (None: none, or, `limited`, not now; `strict`: Busy instead).
        FetchError: couldn't tell (`limited`: also when it failed a few minutes ago; sending,
        not `limited`, tries again)."""
        now = self.clock()
        with self._lock:
            known = self._known(target, now, failures=limited)
            if known is not None:
                if known[0] == "failed":
                    raise FetchError(f"{target}: failed a moment ago")
                return known[1]
            if limited and not self._charge(target, who, now):
                if strict:
                    raise Busy(target)
                return None
        return self._look(target, public)

    def which(self, targets: list[str], public: bool, who: bytes | None = None) -> list[str]:
        """Of `targets`, those that take webmentions (as far as can be told now)."""
        out = []
        for t in targets[:LINKS_MAX]:
            try:
                found = self.endpoint(t, public, who)
            except Exception:  # noqa: BLE001 -- best effort, also where there's no network (Pyodide)
                found = None
            if found:
                out.append(t)
        return out

    def takes(self, targets: list[str], public: bool, who: bytes | None = None) -> dict:
        """For a draft as it's written, at once: {"takes": those of `targets` known to take
        webmentions, "sure": whether the rest are known not to, "pending": whether some are
        being looked up now (ask again shortly)}. What isn't known yet is looked up in the
        background, within the limits (held back: not known, nor pending); one that failed a
        few minutes ago, or is too many to wait for, isn't known either."""
        targets = list(dict.fromkeys(targets[:LINKS_MAX]))
        now = self.clock()
        start = []
        with self._lock:
            for t in targets:
                if self._known(t, now) is not None or t in self._pending:
                    continue
                if len(self._pending) < self.PENDING_MAX and self._charge(t, who, now):
                    self._pending.add(t)
                    start.append(t)
        for t in start:
            self.spawn(lambda t=t: self._background(t, public))
        out, sure, pending = [], True, False
        with self._lock:
            for t in targets:
                known = self._known(t, now)
                if known is not None and known[0] == "ok":
                    if known[1]:
                        out.append(t)
                    continue
                sure = False
                pending = pending or t in self._pending
        return {"takes": out, "sure": sure, "pending": pending}

    def _background(self, target: str, public: bool):
        try:
            self._look(target, public)
        except Exception as e:  # noqa: BLE001 -- kept as failed (_look): not known for a few minutes
            log.debug("webmention lookup of %s: %s", target, e)
        finally:
            with self._lock:
                self._pending.discard(target)


ENDPOINTS = Endpoints()
