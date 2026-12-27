"""The server's directory (the web front end's "Everyone"): a reader that
subscribes to every site on this server's content host, so anyone signed in
can read anyone here -- newest first, by person, whole threads -- without
following them.

It reads the published sites, verified like any follow, in-process (the
server's own LoopFetcher); it holds only what's public anyway. It is an
identity of its own that never publishes (microblog's App needs one), kept
in <web dir>/_directory; deleting that folder just makes it read everything
again. Its store is used from one thread only (`run`).

It also keeps a full-text index of what it holds (`coulomb.search`, in <its folder>/search.sqlite):
posts' and articles' text, pictures' captions, kept up from its store's change log after each
read, so a server searches its own people's posts without a query service.
"""

from __future__ import annotations

import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from coulomb import metrics
from coulomb.ids import identity_text
from coulomb.repo import Repo
from coulomb.search import SearchError, SearchIndex
from coulomb.sync import ALL, subscriptions, sync_source
from coulomb.sync import follow as core_follow
from coulomb.sync import unfollow as core_unfollow
from microblog.app import App
from microblog.schema import ARTICLE, POST

PHOTO = "coulomb.gallery.photo@1"  # (gallery.schema's: a picture post, its caption searched)
SEARCHED = {"post": (POST, ARTICLE), "photo": (PHOTO,)}  # (what a search asks for -> the record types)
SEARCH_KEEP_DAYS = 3650
VISITORS_SHARE = 0.5  # of the searches a second the index takes, what those not signed in may use
FOUND_KEEP_S = 30  # a search by someone not signed in, kept this long for the next asking the same
FOUND_MAX = 256
SEARCH_CONSUMER = "directory.search"  # (its place in the store's change log)


class Directory:
    def __init__(self, base: str | Path, host, fetcher, gallery: bool = False):
        self.dir, self.host, self.fetcher = Path(base), host, fetcher
        self.with_gallery = gallery  # (its picture posts too: the public pages' gallery)
        self.gallery = None
        # (and the rooms this server's sequencer lists: (net, the sequencer's service), set by the
        # public pages; it joins them, and reads whoever says something there)
        self.room_service: tuple | None = None
        self.rooms = None
        self.listed: list[dict] = []
        self.unlisted: set[bytes] = set()  # (sites here whose profile says "index": false)
        self.names: dict[bytes, str] = {}  # (what each site here is called: its profile's name)
        self.names_rev = 0  # (changes when the sites here or their names do)
        self._named: set = set()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="web-directory")
        self.app: App | None = None
        self.errors: dict[bytes, str] = {}
        self._syncing = threading.Lock()
        self._people: tuple | None = None  # (what `people` read it from, and who)
        self.search_index = SearchIndex(self.dir / "search.sqlite", days=SEARCH_KEEP_DAYS)
        self._found: dict[tuple, tuple[float, tuple]] = {}  # (visitors' searches: key -> (when, finds))
        self._visitors = (0, 0)  # (second, visitors' searches in it)
        self._found_lock = threading.Lock()
        self.read_at = 0.0  # (when it last finished reading every site: its search index is as of then)
        metrics.gauge("directory.behind_s", lambda: time.time() - self.read_at if self.read_at else None)
        metrics.gauge("directory.failing", lambda: len(self.errors))  # (sites here it couldn't read)

    def run(self, fn, *a):
        """`fn(app, *a)` on the directory's thread."""
        return self.pool.submit(lambda: fn(self._app(), *a)).result()

    def close(self):
        self.pool.shutdown(wait=False)

    def _app(self) -> App:
        if self.app is None:
            # (never published: the location is only a placeholder it needs)
            where = self.host.sites_url + "_directory/"
            repo = Repo.open(self.dir) if Repo.has_keys(self.dir) else \
                Repo.new(self.dir, [where], label="directory")[0]
            self.app = App(repo, self.fetcher)
            self.app.host.personal = False  # (what everyone reads here: no one's petnames, no tags by who it follows)
            self.app.local_name = self.host.site_name  # (someone here: @name, when their profile isn't read yet)
            self.app.here = urllib.parse.urlsplit(self.host.sites_url).hostname
            if self.with_gallery:
                from gallery.part import attach

                self.gallery = attach(self.app.host)
        return self.app

    # --- reading every site ----------------------------------------------------------------

    def sync(self, only: bytes | None = None) -> int:
        """Subscribe to every published site here (and drop dropped ones),
        then read them (`only`: just that identity's). Returns how many
        changed. A site that fails to read is left as it was."""
        if not self._syncing.acquire(blocking=False):
            return 0
        try:
            return self.run(self._sync, only)
        finally:
            self._syncing.release()

    def sync_soon(self, only: bytes | None = None):
        """`sync`, in the background (no waiting; skipped if one is running)."""
        def go():
            if self._syncing.acquire(blocking=False):
                try:
                    self._sync(self._app(), only)
                finally:
                    self._syncing.release()
        try:
            self.pool.submit(go)
        except RuntimeError:  # closed
            pass

    def _sync(self, app: App, only: bytes | None) -> int:
        with metrics.timed("directory.read"):
            changed = self._read(app, only)
        if only is None:
            self.read_at = time.time()
            with self._found_lock:
                self._found.clear()  # (who's unlisted, and what's held, as of this read)
        return changed

    def _read(self, app: App, only: bytes | None) -> int:
        store = app.store
        sites = {s["iid"]: self.host.site_url(s["name"]) for s in self.host.sites() if s["published"]}
        subs = subscriptions(store)
        rooms = self._rooms(app) if self.room_service is not None else None
        talkers = set(rooms.wants()) if rooms is not None else set()  # (people elsewhere, in a room here)
        for iid in set(subs) - set(sites) - talkers:
            core_unfollow(store, iid)
        for iid, url in sites.items():
            if iid not in subs or subs[iid]["locations"] != [url]:
                core_follow(store, iid, [url], [ALL])
        changed = 0
        for iid in [only] if only in sites else sites:
            try:
                rep = sync_source(store, iid, self.fetcher)
                changed += 0 if rep.unchanged else 1
                self.errors.pop(iid, None)
            except Exception as e:  # noqa: BLE001 -- one bad site doesn't stop the rest
                if self.errors.get(iid) != str(e):
                    print(f"web: directory reading {identity_text(iid)[:16]}…: {e}", file=sys.stderr, flush=True)
                self.errors[iid] = str(e)
        if rooms is not None and only is None:
            changed += self._sync_rooms(app, rooms, set(sites))
        self._indexing(app, sites)
        self._index_text(app)
        return changed

    # --- searching what's held --------------------------------------------------------------

    @staticmethod
    def _text(e) -> str | None:
        """What of a held record is searched (None: it isn't searched)."""
        r = e.record if e is not None and e.live else None
        if not isinstance(r, dict) or not any(r.get("type") in ts for ts in SEARCHED.values()):
            return None
        parts = [r.get("title"), r.get("text")] + [x.get("alt") for x in r.get("embeds") or () if isinstance(x, dict)]
        return " ".join(x for x in parts if isinstance(x, str) and x.strip()) or None

    def _index_text(self, app: App):
        """Bring the search index up to the store: what changed since last time (its change
        log), or everything (the first time, or the log moved on past it)."""
        store, idx = app.store, self.search_index
        at = store.consumer_rev(SEARCH_CONSUMER)
        if at is None or store.lost_changes(at):
            idx.db.execute("DELETE FROM pending")
            ids = [r[0] for r in store.q("SELECT id FROM entities")]
        else:
            ids = list(dict.fromkeys(k for _r, kind, _m, k in store.changes_since(at)
                                     if kind == "entity" and isinstance(k, bytes)))
        rev = store.change_seq()
        idx.db.execute("BEGIN")
        for eid in ids:
            e = store.entity(eid)
            text = self._text(e)
            if text is None:
                idx.remove(eid)
            else:
                idx.add(eid, e.owner, e.created or 0, text, e.record["type"])
        idx.db.execute("COMMIT")
        store.set_consumer_rev(SEARCH_CONSUMER, rev)

    def photos(self, before: bytes | None = None, n: int = 30, skip=None) -> dict:
        """A page of every picture post here, newest first (the gallery's view, ids as text)."""
        from .profile_gallery import _texts

        return self.run(lambda app: _texts(self.gallery.feed(before, n, None, skip, held=True)))

    def photos_found(self, q: str, before: list | None = None, n: int = 30, skip=None, visitor=None) -> dict:
        """Picture posts here whose captions (or pictures' descriptions) have every word of `q`,
        as `photos`. SearchError: as `search`."""
        from .profile_gallery import _texts

        eids, older = self.search(q, "photo", n, before, skip, visitor)

        def go(app: App):
            items = [self.gallery.summary(e, skip) for e in map(app.store.entity, eids) if e is not None]
            return _texts({"items": items, "older": older})
        return self.run(go)

    def cards(self, eids: list[bytes], viewer: bytes) -> list[dict]:
        """Posts' cards, for `viewer` (`search`'s finds)."""
        return self.run(lambda app: [app.card(e, viewer=viewer) for e in eids])

    def search(self, q: str, what: str = "post", n: int = 30, before: list | None = None,
               skip=None, visitor=None) -> tuple[list[bytes], list | None]:
        """Held posts (`what`: "post", posts and articles; "photo", pictures) with every word
        of `q`, newest first: ([entity id], the cursor for older). `skip(eid)`: what not to
        show (mutes, the unlisted, what the server doesn't carry). SearchError: a search too
        long, or too many at once. `visitor`: someone not signed in, their address's rate
        (`coulomb.handles.Rate`): the same search again soon is answered from before, else it
        takes from that rate and from visitors' share of the index's (VISITORS_SHARE), never
        from what's left for those signed in (`skip`: the same for every visitor)."""
        idx = self.search_index
        key = (what, " ".join(q.lower().split()), n, tuple(before) if before else None)
        if visitor is not None:
            with self._found_lock:
                kept = self._found.get(key)
            if kept is not None and time.monotonic() - kept[0] < FOUND_KEEP_S:
                return list(kept[1][0]), kept[1][1]
            if not visitor.take() or self._visitors_busy(idx.qps):
                raise SearchError("busy: try again in a moment")
        else:
            idx.limit()
        types = SEARCHED[what]

        def go(app: App):
            out, cur = [], before
            while len(out) < n:  # (asking for what's still missing: the cursor stays where the page ends)
                got, cur = idx.search(q, n - len(out), cur)
                for eid, _owner, _c in got:
                    e = app.store.entity(eid)
                    if self._text(e) is not None and e.record["type"] in types and not (skip and skip(eid)):
                        out.append(eid)
                if cur is None:
                    break
            return out, cur
        found = self.run(go)
        if visitor is not None:
            with self._found_lock:
                self._found.pop(key, None)
                self._found[key] = (time.monotonic(), found)
                while len(self._found) > FOUND_MAX:
                    self._found.pop(next(iter(self._found)))
        return found

    def _visitors_busy(self, qps: float) -> bool:
        """Past those not signed in's share of the searches a second (counted when it is)."""
        with self._found_lock:
            now = int(time.monotonic())
            sec, n = self._visitors
            n = n + 1 if sec == now else 1
            self._visitors = (now, n)
            busy = n > max(1, int(qps * VISITORS_SHARE))
        if busy:
            metrics.limited("search.visitors")
        return busy

    def _indexing(self, app: App, sites: dict):
        """Who asks not to be listed or indexed (their profiles: coulomb.profiles); and the host
        told, for their files (an owner changing it elsewhere, or before this server knew)."""
        names = {s["iid"]: s["name"] for s in self.host.sites()}
        out, called = set(), {}
        for iid in sites:
            about = app.host.profiles.get(iid)
            on = about["index"]
            if about["name"]:
                called[iid] = about["name"]
            if not on:
                out.add(iid)
            if iid in names and self.host.unindexed(self.host.resolve(names[iid])) == on:
                self.host.set_indexed(names[iid], on)
        if called != self.names or set(names) != self._named:
            self.names_rev += 1
        self._named = set(names)
        self.unlisted, self.names = out, called

    def _rooms(self, app: App):
        if self.rooms is None:
            from chat.app import Chat

            app.repo.dm.net = self.room_service[0]  # (this server's sequencer: in-process)
            self.rooms = Chat(app.host).rooms
        return self.rooms

    def _sync_rooms(self, app: App, rooms, local: set) -> int:
        """Join the rooms listed here (and leave those that aren't any more), read their logs,
        and read the people from elsewhere who said something in them (that only)."""
        try:
            self.listed = rooms.listed(self.room_service[1], self.fetcher)
        except Exception as e:  # noqa: BLE001 -- the sequencer's trouble: as it was
            print(f"web: directory listing rooms: {e}", file=sys.stderr, flush=True)
            return 0
        want = {x["room"]: x["code"] for x in self.listed}
        joined = rooms.joined()
        for rid in set(joined) - set(want):
            rooms.leave(rid)
        for rid, code in want.items():
            if rid not in joined:
                rooms.join(code)
        try:
            rooms.read_logs(self.fetcher)
        except Exception as e:  # noqa: BLE001 -- next time
            print(f"web: directory reading rooms: {e}", file=sys.stderr, flush=True)
        store, changed = app.store, 0
        subs = subscriptions(store)
        for iid, w in rooms.wants().items():
            if iid in local or not w.locations:
                continue
            sel = rooms.selections(iid)
            if iid not in subs or subs[iid]["locations"] != w.locations or \
                    [x.to_cbor() for x in subs[iid]["selections"]] != [x.to_cbor() for x in sel]:
                core_follow(store, iid, list(w.locations), sel)
            try:
                changed += 0 if sync_source(store, iid, self.fetcher).unchanged else 1
            except Exception as e:  # noqa: BLE001 -- one bad site doesn't stop the rest
                if self.errors.get(iid) != str(e):
                    print(f"web: directory reading {identity_text(iid)[:16]}…: {e}", file=sys.stderr, flush=True)
                self.errors[iid] = str(e)
        return changed

    # --- views (for a viewer: their reactions, their mutes) ---------------------------------

    def everyone(self, viewer: bytes, muted: set, n: int = 50, before: bytes | None = None,
                 weights: dict | None = None, follows: set = frozenset()) -> tuple[list[dict], bytes | None]:
        """A page of everyone's posts here, newest first, older than `before` (cut by time, as
        Home is), ordered within the page by `weights` (design C.RK) for the reader `viewer`,
        who follows `follows` (closeness and the rest: theirs, read from what's held here),
        each with its newest replies under it, as Home's ([{"card", "replies", "rest"}]:
        App.threads); and where the next older page starts (None: no more)."""
        from coulomb.ids import owner_of

        def go(app: App):
            got, older = app.home_page(n, before)
            got = app.ranked([e for e in got if owner_of(e) not in muted], weights or {}, (viewer, set(follows)))
            return app.threads([app.card(e, viewer=viewer) for e in got], viewer, set(muted)), older
        return self.run(go)

    def people(self, q: str = "", after: str = "", n: int = 30, listed: bool = False) -> tuple[list[dict], str | None]:
        """A page of the people here, by name (their site's), after `after`: [{"iid", "name",
        "called" (their profile's name, or ""), "bio", "avatar" (an object id, or None),
        "listed"}], and the name the next page starts after (None: no more). `q`: only those
        with every word of it in their names or bio. `listed`: only those who are in the public
        index (their profiles' "index": who isn't is left out of what's shown to anyone)."""
        sites = sorted((s["name"], s["iid"]) for s in self.host.sites() if s["published"] and s.get("iid"))

        def go(app: App) -> list[dict]:
            key = (tuple(sites), app.store.change_seq())
            if self._people is None or self._people[0] != key:
                everyone = []
                for name, iid in sites:
                    try:
                        p = app.profile_of(iid)
                    except Exception:  # noqa: BLE001 -- not read yet (or unreadable): just its name
                        p = {"name": None, "bio": "", "avatar": None}
                    called = p["name"] or ""
                    if called in (name, identity_text(iid)[:12] + "…"):  # (theirs, or the stand-in for none yet)
                        called = ""
                    everyone.append({"iid": iid, "name": name, "called": called or "", "bio": p["bio"] or "",
                                     "avatar": p["avatar"], "listed": iid not in self.unlisted,
                                     "words": f"{name} {called or ''} {p['bio'] or ''}".casefold()})
                self._people = (key, everyone)
            return self._people[1]
        everyone = self.run(go)
        words = q.casefold().split()[:8]
        got = [p for p in everyone if p["name"] > after and all(w in p["words"] for w in words)
               and (p["listed"] or not listed)]
        return got[:n], (got[n - 1]["name"] if len(got) > n else None)

    def about_link(self, url: str, viewer: bytes, muted: set, n: int = 50) -> list[dict]:
        """Posts here (every site this server holds) about a page elsewhere (design C.LK)."""
        return self.run(lambda app: app.about_link(url, n, viewer=viewer, muted=muted))

    def person(self, iid: bytes, viewer: bytes, n: int = 50) -> tuple[dict, list[dict]]:
        def go(app: App):
            return app.profile_of(iid), [app.card(e, viewer=viewer) for e in app.posts_by(iid, n)]
        return self.run(go)

    def thread(self, eid: str, viewer: bytes, muted: set) -> dict:
        return self.run(lambda app: app.view(["post", eid], viewer=viewer, muted=muted))

    def blob(self, oid: str) -> bytes | None:
        """An image of someone here (fetched from their site the first time)."""
        from coulomb.ids import parse_object
        from coulomb.media import IMAGE_MAX

        data = self.run(lambda app: app.blob(parse_object(oid), fetch=True))
        return data if data is not None and len(data) <= IMAGE_MAX else None

    def holds(self, iid: bytes) -> bool:
        """Someone here, read in full (not someone elsewhere read for a room only)."""
        here = any(s["iid"] == iid and s["published"] for s in self.host.sites())
        return here and self.run(lambda app: iid in subscriptions(app.store))
