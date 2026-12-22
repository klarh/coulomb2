"""The server's directory (the web front end's "Everyone"): a reader that
subscribes to every site on this server's content host, so anyone signed in
can read anyone here -- newest first, by person, whole threads -- without
following them.

It reads the published sites, verified like any follow, in-process (the
server's own LoopFetcher); it holds only what's public anyway. It is an
identity of its own that never publishes (microblog's App needs one), kept
in <web dir>/_directory; deleting that folder just makes it read everything
again. Its store is used from one thread only (`run`).
"""

from __future__ import annotations

import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from coulomb.ids import identity_text
from coulomb.repo import Repo
from coulomb.sync import ALL, subscriptions, sync_source
from coulomb.sync import follow as core_follow
from coulomb.sync import unfollow as core_unfollow
from microblog.app import App


class Directory:
    def __init__(self, base: str | Path, host, fetcher):
        self.dir, self.host, self.fetcher = Path(base), host, fetcher
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="web-directory")
        self.app: App | None = None
        self.errors: dict[bytes, str] = {}
        self._syncing = threading.Lock()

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
        store = app.store
        sites = {s["iid"]: self.host.site_url(s["name"]) for s in self.host.sites() if s["published"]}
        subs = subscriptions(store)
        for iid in set(subs) - set(sites):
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
        return changed

    # --- views (for a viewer: their reactions, their mutes) ---------------------------------

    def everyone(self, viewer: bytes, muted: set, n: int = 50, before: bytes | None = None,
                 weights: dict | None = None, follows: set = frozenset()) -> tuple[list[dict], bytes | None]:
        """A page of everyone's posts here, newest first, older than `before` (cut by time, as
        Home is), ordered within the page by `weights` (design C.RK) for the reader `viewer`,
        who follows `follows` (closeness and the rest: theirs, read from what's held here);
        and where the next older page starts (None: no more)."""
        from coulomb.ids import owner_of

        def go(app: App):
            got, older = app.home_page(n, before)
            got = app.ranked([e for e in got if owner_of(e) not in muted], weights or {}, (viewer, set(follows)))
            return [app.card(e, viewer=viewer) for e in got], older
        return self.run(go)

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
        return self.run(lambda app: iid in subscriptions(app.store))
