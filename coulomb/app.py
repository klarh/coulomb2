"""An identity's app: its repository and messaging, with parts attached
(design C.X.9). The core's own ideas -- the repository, whom it follows
(`app.follows`), direct messages (`repo.dm`), circles (`repo.circles`),
the private tier -- are here for every part; what a part adds (a
microblog, chat, ...) attaches to it:

    app = App(repo, fetcher)
    blog = microblog.attach(app)      # a site, follows
    chat = chat.attach(app)           # conversations, groups, rooms
    app.sync()                        # what every part reads
    app.publish(target)               # what every part renders, then the repository

A part may be:

- a reader (`coulomb.reading`): `wants()`, `of(iid)` and `upkeep()`, so one
  sync reads what every part declares, once;
- a renderer: `render()`, its derived files brought up to date before a
  publish;
- told of a publish: `after_publish()`;
- what people are called: `name(iid)` (`app.name`: the first part that
  says, else the identity's text).

Parts are found by their type (`app.part(Chat)`). The core's circles and
follows are the first parts of every app: whom it follows is wanted at
their locations, and each part says what it reads of them (`of`).
"""

from __future__ import annotations

from typing import TypeVar

from . import reading
from .box import BoxError
from .follows import Follows
from .ids import identity_text
from .repo import Repo
from .sync import subscriptions
from .transport import Fetcher, HttpFetcher

T = TypeVar("T")


class App:
    def __init__(self, repo: Repo, fetcher: Fetcher | None = None):
        self.repo = repo
        self.store = repo.store
        self.me = repo.iid
        self.fetcher = fetcher or HttpFetcher()
        # aggregation services this reader uses (C.A.3): {"heads", "query": {"url", "key"},
        # "cache": base url, "net": how to call them}; None: read every author directly
        self.aggregator: dict | None = None
        self.follows = Follows(self)
        self.parts: list = [repo.circles, self.follows]

    # --- parts ------------------------------------------------------------------------------

    def add(self, part: T) -> T:
        """Attach a part (see the module's doc for what it may be)."""
        self.parts.append(part)
        return part

    def part(self, kind: type[T]) -> T | None:
        """The attached part of this type, if any."""
        return next((p for p in self.parts if isinstance(p, kind)), None)

    def name(self, iid: bytes) -> str:
        """What `iid` is called: the first part that says (the microblog: their profile)."""
        for p in self.parts:
            if hasattr(p, "name"):
                got = p.name(iid)
                if got:
                    return got
        return identity_text(iid)[:12]

    @property
    def readers(self) -> list:
        return [p for p in self.parts if hasattr(p, "wants")]

    # --- reading ----------------------------------------------------------------------------

    def subscribe(self) -> set[bytes]:
        """Subscriptions in line with what every part declares (what's
        followed may come from another of my devices). Returns who was (re)subscribed."""
        wanted, locked = reading.plan(self.readers, me=self.me)
        return reading.reconcile(self.store, wanted, locked)

    def sync(self, fetcher: Fetcher | None = None, only=None) -> dict:
        """Read what every part declares (`coulomb.reading`), let each keep
        up, and read at once whoever that brought in (joining a group).
        `only`: read just these people this time (a light check), and the new ones."""
        reps = reading.sync(self.store, self.readers, lambda skip: self._read(fetcher, skip), only, self.me)
        try:
            self.repo.box_upkeep()  # (a stale box key replaced, keyrings delivered: C.K.3)
        except BoxError:
            pass  # (the private tier locked: at the next sync)
        return reps

    def reader(self, fetcher: Fetcher | None = None) -> Fetcher:
        """How to fetch: ours, trying the aggregator's cache first for immutable files (verified the same)."""
        f = fetcher or self.fetcher
        agg = self.aggregator or {}
        if not agg.get("cache"):
            return f
        from .aggregate import CacheFetcher

        owners = {loc: iid for iid, sub in subscriptions(self.store).items() for loc in sub["locations"]}
        return CacheFetcher(f, [agg["cache"]], owners)

    def _read(self, fetcher, skip) -> dict:
        """Every source (but `skip`): through the head relay if there is one
        (only the heads that changed, verified as if fetched), else directly."""
        f = self.reader(fetcher)
        agg = self.aggregator or {}
        if agg.get("heads"):
            from .aggregate import relay_sync
            from .services import ServiceError
            from .transport import FetchError

            try:
                return relay_sync(self.store, agg["net"], agg["heads"], f, skip=skip)
            except (ServiceError, FetchError, OSError, ValueError):
                pass  # (the relay is down: read everyone directly)
        return self.repo.sync(f, skip=skip)

    # --- publishing -------------------------------------------------------------------------

    def render(self):
        """Every part's derived files brought up to date."""
        for p in list(self.parts):
            if hasattr(p, "render"):
                p.render()

    def publish(self, target) -> dict:
        """Render what changed, then mirror changed files (protocol and
        derived) to the target: work is proportional to the change."""
        self.render()
        out = self.repo.publish(target)
        for p in list(self.parts):
            if hasattr(p, "after_publish"):
                p.after_publish()
        return out
