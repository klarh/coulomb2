"""Replies, likes and reposts from elsewhere (design C.AP): what other sites send
to the account's webmention receiver (IndieWeb sites, and services such as Brid.gy
that turn Mastodon or Bluesky replies into webmentions), read back from that
receiver's jf2 feed.

The receiver is the account's choice (`MicroblogApp.set_syndication`, receive=):
this server's own (`coulomb.webmention`, `syndication.own_receiver`) or
webmention.io (`syndication.webmention_io`, read with its API token). Both
answer the same jf2 feed, so this module reads either alike:

  * `refresh`: what's new since the last read, kept on this device (never
    published): the app's list of activity from elsewhere, newest first.
  * `for_post`: what a post got, read when it's looked at (a few minutes cached),
    so what its senders deleted is gone too.
  * Showing a reply on my site is my own record (`schema.remote`): published,
    signed, routed like any reply. When its sender deletes it (it's no longer in
    the receiver's answer about that post), it's deleted here too. Which ones: those
    I choose ("display": "choose", the default), or every reply but those I hide
    ("all": shown as they're read).
  * Hiding one (any item: a reply, like, repost or mention) is a presentation record
    of mine about its address saying "hidden" (the curator layer, like any): it's left
    out of the app's lists, taken off my site, and in "all" it isn't shown again.
    Hiding everyone from one address is the same about the author's address ("all").
    Kept in the box instead, it's hidden in my app only.
  * Reading is each account's choice: with no receiver chosen nothing is read or
    shown, and turning it off takes what my site showed off it.

Items are other people's words: they're kept as plain text, capped, and shown
from escaped text; their pictures are never fetched."""

from __future__ import annotations

import json
import time
import urllib.parse
from datetime import datetime

from coulomb.transport import FetchError

HIDDEN_MAX = 10_000  # hides (presentation records saying "hidden") at most
ITEMS, SINCE = "fediverse.items", "fediverse.since"  # (device state: the newest items, and where reading stopped)
ITEMS_MAX = 500  # items this device keeps for the list
PAGE = 100  # items asked for at a time
TEXT_MAX = 2000
CACHE_S = 120  # a post's items, kept this long
REFRESH_S = 30  # the receiver is read at most this often (a page shown again soon reads nothing)
KINDS = {"in-reply-to": "reply", "like-of": "like", "repost-of": "repost", "mention-of": "mention",
         "bookmark-of": "bookmark"}  # jf2's wm-property -> ours


def _ms(value) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        d = datetime.fromisoformat(value)
    except ValueError:
        return None
    if d.tzinfo is None:
        return None
    return int(d.timestamp() * 1000)


def _str(value, most: int) -> str:
    return value[:most] if isinstance(value, str) else ""


def _http(value) -> str | None:
    from .syndication import web_url

    return web_url(value)


def normalize(entry) -> dict | None:
    """A jf2 entry (webmention.io's, or our receiver's: the same shape) as an item:
    {"id", "kind": reply | like | repost | mention | bookmark, "target", "source", "url",
    "author": {"name", "url"}, "text", "at" (ms), "received"}; None if it isn't one (or it's
    private: never shown here)."""
    if not isinstance(entry, dict) or entry.get("wm-private"):
        return None
    kind = KINDS.get(entry.get("wm-property"))
    target, source = _http(entry.get("wm-target")), _http(entry.get("wm-source"))
    if kind is None or target is None or source is None:
        return None
    author = entry.get("author") if isinstance(entry.get("author"), dict) else {}
    content = entry.get("content")
    text = content.get("text") if isinstance(content, dict) else content if isinstance(content, str) else ""
    text = _str(text, TEXT_MAX).strip()
    received = _str(entry.get("wm-received"), 40)
    return {"id": _str(str(entry.get("wm-id", "")), 64) or source, "kind": kind, "target": target,
            "source": source, "url": _http(entry.get("url")) or source,
            "author": {"name": " ".join(_str(author.get("name"), 200).split())[:100],
                       **({"url": _http(author.get("url"))} if _http(author.get("url")) else {})},
            "text": text, "at": _ms(entry.get("published")) or _ms(received) or 0, "received": received}


def parse(data: bytes | None) -> list[dict]:
    """A jf2 feed's items (what isn't an item is left out)."""
    if not data:
        return []
    try:
        feed = json.loads(data[:4_000_000])
    except (ValueError, UnicodeDecodeError):
        return []
    children = feed.get("children") if isinstance(feed, dict) else None
    return [x for x in (normalize(c) for c in children or ()) if x is not None]


def feed_url(s: dict, **params) -> str:
    """The receiver's feed with `params` (and the read token, when there is one)."""
    url = s["feed"]
    q = {k: v for k, v in params.items() if v is not None}
    if s.get("token"):
        q["token"] = s["token"]
    return url + ("&" if "?" in url else "?") + urllib.parse.urlencode(q) if q else url


def via(s: dict) -> str:
    return s.get("receive") or ""


class Fediverse:
    """The microblog's reader of what came back (`app.fediverse`)."""

    def __init__(self, app):
        self.app = app
        self._cache: dict[str, tuple[float, list]] = {}
        self._read = 0.0

    def _settings(self) -> dict:
        s = self.app.settings()["syndication"]
        return s if s.get("feed") else {}

    def _get(self, url: str) -> bytes | None:
        return self.app.fetcher.get(url)

    def refresh(self, force: bool = False) -> int:
        """Read what's new since the last read (a page at a time, oldest first); returns how
        many new items. Best effort: a failure leaves things as they were. Not again within
        REFRESH_S unless `force`."""
        s = self._settings()
        if not s or not force and time.monotonic() - self._read < REFRESH_S:
            return 0
        self._read = time.monotonic()
        store = self.app.store
        since = store.state(SINCE)
        items = store.state(ITEMS) or []
        seen = {x["id"]: i for i, x in enumerate(items)}
        new = 0
        for _ in range(10):  # (at most this many pages a read: the rest next time)
            try:
                got = parse(self._get(feed_url(s, since=since, **{"sort-dir": "up", "per-page": PAGE})))
            except FetchError:
                break
            for x in got:
                if x["id"] in seen:  # (sent again: changed)
                    items[seen[x["id"]]] = x
                else:
                    seen[x["id"]] = len(items)
                    items.append(x)
                    new += 1
                if x["received"] and (since is None or x["received"] > since):
                    since = x["received"]
            if len(got) < PAGE:
                break
        store.set_state(ITEMS, items[-ITEMS_MAX:])
        store.set_state(SINCE, since)
        if new and s.get("display") == "all":
            self._show_new([x for x in items[-new:] if x["kind"] == "reply"], s)
        return new

    def recent(self, n: int = 50) -> list[dict]:
        """The newest items this device has read, newest first, each with whether I show it."""
        hidden = self.hidden()
        items = [x for x in reversed(self.app.store.state(ITEMS) or []) if not self._is_hidden(x, hidden)][:n]
        shown = self._shown_sources()
        return [{**x, "shown": x["source"] in shown or x["url"] in shown} for x in items]

    def post_url(self, eid: bytes) -> str | None:
        from .views import post_path

        base = self.app.store.config("microblog.base_url")
        return base + post_path(eid) if base else None

    def for_post(self, eid: bytes, fresh: bool = False) -> list[dict] | None:
        """What a post of mine got, oldest first, each with "shown" (the remote record's id,
        when I show it on my site) and "hidden" (what I hid it by, if I did); None if it can't
        be read now.
        Replies I show whose senders have deleted them are deleted here too; with
        "display": "all", replies not shown yet (and not hidden) are shown."""
        s, url = self._settings(), self.post_url(eid)
        if not s or url is None:
            return []
        hit = self._cache.get(url)
        if hit is not None and not fresh and time.monotonic() - hit[0] < CACHE_S:
            items = hit[1]
        else:
            try:
                items = parse(self._get(feed_url(s, target=url, **{"sort-dir": "up", "per-page": PAGE})))
            except FetchError:
                return None
            items = [x for x in items if x["target"] == url]
            self._cache[url] = (time.monotonic(), items)
            if len(items) < PAGE:
                self._follow_deletes(eid, items, via(s))
            if s.get("display") == "all":
                self._show_new([x for x in items if x["kind"] == "reply"], s)
        shown, hidden = self._shown(eid), self.hidden()
        return [{**x, "shown": shown.get(x["source"]) or shown.get(x["url"]), "hidden": self._is_hidden(x, hidden)}
                for x in items]

    def _remotes(self, eid: bytes | None = None):
        """My remote records (all, or those under post `eid`): live entities."""
        from coulomb.ids import entity_of_key, prefix_range
        from coulomb.index import links_prefix, time_prefix

        from .schema import REMOTE

        st, me = self.app.store, self.app.me
        rows = st.range("links", *prefix_range(links_prefix("reply", eid)), owner=me) if eid is not None \
            else st.range("time", *prefix_range(time_prefix(REMOTE)), owner=me)
        for k, _ in rows:
            e = st.entity(entity_of_key(k))
            if e is not None and e.live and e.record and e.record.get("type") == REMOTE:
                yield e

    def _shown(self, eid: bytes) -> dict[str, bytes]:
        out = {}
        for e in self._remotes(eid):
            for key in ("source", "url"):
                if isinstance(e.record.get(key), str):
                    out[e.record[key]] = e.id
        return out

    def _shown_sources(self) -> set[str]:
        return {e.record[k] for e in self._remotes() for k in ("source", "url") if isinstance(e.record.get(k), str)}

    def _follow_deletes(self, eid: bytes, items: list[dict], where: str):
        """A reply I show that its receiver no longer has for this post (its sender deleted
        it): deleted from my site too. Only those read from the same receiver."""
        have = {x["source"] for x in items} | {x["url"] for x in items}
        for e in list(self._remotes(eid)):
            if e.record.get("via") == where and not ({e.record.get("source"), e.record.get("url")} & have):
                self.app.repo.delete(e.id)

    # --- hiding: a presentation record of mine about the address, "hidden" (C.AP.9) ------------

    def hidden(self, public_only: bool = False) -> dict[str, bool]:
        """What I hid by address: {address: whether it's an author's (everything from them)}
        (`public_only`: what my site leaves out; else my app-only hides too)."""
        return {t: m["value"] == "all" for t, m in self.app.hidden_marks().items()
                if isinstance(t, str) and (m["public"] or not public_only)}

    @staticmethod
    def _is_hidden(x: dict, hidden: dict) -> str | None:
        """The key I hid it by (its source or address, or its author's address), or None."""
        return next((k for k in (x["source"], x["url"], x["author"].get("url")) if k and k in hidden), None)

    def hide_item(self, item: dict, author: bool = False, public: bool = True):
        """Hide an item from elsewhere (or, `author`, everything from its author's address): out of
        the app's lists, and (`public`) off my site, not shown there again. Public hides are
        presentation records of mine, like any; `public=False` keeps it in the box."""
        from .syndication import web_url

        key = web_url(item["author"].get("url")) if author else item["source"]
        if key is None:
            raise ValueError("there's no address to hide them by")
        if len(self.app.hidden_marks()) >= HIDDEN_MAX:
            raise ValueError("too many hidden: unhide some first")
        self.app.set_hidden(key, "all" if author else True, public)
        if public:
            keys = {key} if author else {item["source"], item["url"]}
            for e in list(self._remotes()):
                if {e.record.get("source"), e.record.get("url")} & keys or \
                        author and (e.record.get("who") or {}).get("url") == key:
                    self.app.repo.delete(e.id)
        self._cache.clear()

    def find(self, item_id: str, eid: bytes | None = None) -> dict:
        """An item by its id: among what a post of mine got (`eid`), else what was read lately."""
        items = (self.for_post(eid) or []) if eid is not None else (self.app.store.state(ITEMS) or [])
        got = next((x for x in items if x["id"] == item_id), None)
        if got is None:
            raise ValueError("no such item")
        return got

    def unhide(self, key: str):
        """Show it again (with "display": "all", on my site too, when it's next read)."""
        self.app.set_hidden(key, None)
        self._cache.clear()

    def hidden_list(self) -> list[dict]:
        return [{"key": t, "who": m["value"] == "all", "public": m["public"]}
                for t, m in self.app.hidden_marks().items() if isinstance(t, str)]

    def unshow_all(self):
        """Take every reply from elsewhere off my site (reading was turned off)."""
        for e in list(self._remotes()):
            self.app.repo.delete(e.id)
        self._cache.clear()

    def _show_new(self, replies: list[dict], s: dict):
        """"display": "all": show the replies to my public posts not shown or hidden yet."""
        from coulomb.ids import parse_object

        from .views import post_path

        base = self.app.store.config("microblog.base_url")
        if not base or not replies:
            return
        hidden, shown = self.hidden(public_only=True), self._shown_sources()
        for x in replies:
            if self._is_hidden(x, hidden) or x["source"] in shown or x["url"] in shown:
                continue
            rest = x["target"][len(base):] if x["target"].startswith(base) else ""
            if not (rest.startswith("post/") and rest.endswith(".html")):
                continue
            try:
                eid = parse_object(rest[len("post/"):-len(".html")])
            except ValueError:
                continue
            if self._showable(eid) and post_path(eid) == rest:
                self._create(eid, x, s)
                shown.add(x["source"])

    def _showable(self, eid: bytes) -> bool:
        from . import schema

        e = self.app.store.entity(eid)
        return (e is not None and e.owner == self.app.me and e.live and (e.record or {}).get("type") in schema.WRITTEN
                and self.app.circle_posts.of(eid) is None)

    def _create(self, eid: bytes, item: dict, s: dict) -> bytes:
        from . import schema
        from .schema import first_oid

        e = self.app.store.entity(eid)
        rec = schema.remote(eid, first_oid(e.record, "root") or eid, {**item, "via": via(s)})
        return self.app.repo.create(rec)

    def show(self, eid: bytes, item_id: str) -> bytes:
        """Show a reply from elsewhere under my post on my site (`schema.remote`): published,
        and deleted again when its sender deletes it."""
        if self.app.circle_posts.of(eid) is not None or self.app.store.entity(eid) is None:
            raise ValueError("only replies to my public posts can be shown")
        items = self.for_post(eid, fresh=True)
        if items is None:
            raise ValueError("the receiver can't be read just now")
        item = next((x for x in items if x["id"] == item_id), None)
        if item is None or item["kind"] != "reply":
            raise ValueError("no such reply")
        if item["shown"]:
            return item["shown"]
        if not self._showable(eid):
            raise ValueError("only replies to my own posts can be shown")
        if item["hidden"]:
            self.unhide(item["source"])
        self._cache.pop(self.post_url(eid) or "", None)
        return self._create(eid, item, self._settings())

    def hide(self, remote_id: bytes):
        """Stop showing a reply from elsewhere on my site (its record is deleted; with "display":
        "all", it's hidden too, so it isn't shown again)."""
        from coulomb.ids import owner_of

        from .schema import REMOTE

        e = self.app.store.entity(remote_id)
        if owner_of(remote_id) != self.app.me or e is None or (e.record or {}).get("type") != REMOTE:
            raise ValueError("not a reply from elsewhere that I show")
        if self._settings().get("display") == "all" and isinstance(e.record.get("source"), str):
            self.app.set_hidden(e.record["source"], True)  # (else it's shown again when next read)
        self.app.repo.delete(remote_id)
        self._cache.clear()
