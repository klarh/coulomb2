"""Optional open-web syndication (design C.L.4), each off until the identity
turns it on (`MicroblogApp.set_syndication`):

  * WebSub: the feeds name a hub, and after a publish that changed the feed the
    hub is pinged, so subscribed readers get new posts at once instead of polling.
  * Webmention: pages name a receiver (one the user signs up for, e.g.
    webmention.io: a static site can't receive), and new posts notify the pages
    they link to, which can show the post as a reply or mention.
  * Bridgy Fed: the site becomes a fediverse (ActivityPub) and Bluesky account;
    each new post is sent to it by webmention.

Everything here runs after a publish, best effort: a failure is logged and the
post stays sent to everyone else. Only public posts are ever sent."""

from __future__ import annotations

import re
import urllib.parse

from coulomb.transport import FetchError, http_request

BRIDGY_FED = "https://fed.brid.gy/"
BRIDGY_WEBMENTION = "https://fed.brid.gy/webmention"
LINKS_MAX = 10  # targets notified per post
_LINK_RE = re.compile(r"<(?:link|a)\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(r'([a-z-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))', re.IGNORECASE)
_URL_RE = re.compile(r"\bhttps?://[^\s<>\"']+[^\s<>\"'.,;:!?)\]]", re.IGNORECASE)


def clean(value: dict | None) -> dict:
    """The settings as stored: {"websub": hub URL, "webmention": receiver URL, "bridgy",
    "mentions": bool (send webmentions to linked pages)}; what's off is left out."""
    value = value or {}
    out = {}
    for k in ("websub", "webmention"):
        u = value.get(k)
        if isinstance(u, str) and u.strip():
            u = u.strip()
            if not u.startswith("https://"):
                raise ValueError(f"{k}: an https:// URL")
            out[k] = u
    for k in ("bridgy", "mentions"):
        if value.get(k):
            out[k] = True
    return out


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
