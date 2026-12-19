"""Optional open-web syndication (design C.L.4), each off until the identity
turns it on (`MicroblogApp.set_syndication`):

  * WebSub: the feeds name a hub, and after a publish that changed the feed the
    hub is pinged, so subscribed readers get new posts at once instead of polling.
  * Webmention: pages name a receiver (one the user signs up for, e.g.
    webmention.io: a static site can't receive), and new posts notify the pages
    they link to, which can show the post as a reply or mention.
  * Receiving: replies, likes and reposts from other sites come back as webmentions to a receiver,
    either this server's own (`coulomb.webmention`) or webmention.io; the app
    reads what it got from the receiver's jf2 feed (`microblog.fediverse`).

Everything here runs after a publish, best effort: a failure is logged and the
post stays sent to everyone else. Only public posts are ever sent."""

from __future__ import annotations

import re
import urllib.parse

from coulomb.transport import FetchError, http_request

LINKS_MAX = 10  # targets notified per post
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


def _post(url: str, fields: dict, allow=None) -> int:
    if allow and not allow(url):  # (a page names its endpoint: never one inside the server's network)
        raise FetchError(f"{url}: not allowed from here")
    status, _ = http_request("POST", url, {"Content-Type": "application/x-www-form-urlencoded"},
                             form_body(fields), 15, allow)
    return status


def ping_hub(hub: str, topics: list[str], allow=None) -> None:
    """WebSub publish ping: the hub fetches the topics and pushes them to subscribers."""
    for t in topics:
        status = _post(hub, {"hub.mode": "publish", "hub.url": t}, allow)
        if status >= 300:
            raise FetchError(f"{hub}: HTTP {status}")


def links_in(text: str) -> list[str]:
    """The http(s) links a post's text makes, in order, at most LINKS_MAX."""
    out = list(dict.fromkeys(m.group(0) for m in _URL_RE.finditer(text)))
    return out[:LINKS_MAX]


def discover(target: str, fetcher) -> str | None:
    """A page's webmention endpoint, from its HTML (<link>/<a rel=webmention>),
    resolved against the page. (HTTP Link headers aren't seen: the fetcher
    returns bodies only, and most sites put the link in the HTML too.)"""
    try:
        body = fetcher.get(target)
    except FetchError:
        return None
    if not body:
        return None
    html = body[:200_000].decode("utf-8", "replace")
    for tag in _LINK_RE.findall(html):
        attrs = {m.group(1).lower(): next(g for g in m.groups()[1:] if g is not None) for m in _ATTR_RE.finditer(tag)}
        if "webmention" in attrs.get("rel", "").lower().split() and "href" in attrs:
            url = urllib.parse.urljoin(target, attrs["href"])
            return url if url.startswith(("https://", "http://")) else None
    return None


def send(source: str, target: str, endpoint: str, allow=None) -> None:
    status = _post(endpoint, {"source": source, "target": target}, allow)
    if status >= 300:
        raise FetchError(f"{endpoint}: HTTP {status}")
