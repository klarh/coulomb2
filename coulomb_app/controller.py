"""What the app does, independent of any UI toolkit (tested headless).

One device directory holds the Coulomb repo plus `app.json` (where this
device publishes). Every device of an identity is a writer and a publisher:
`post()` commits, renders the pages the post affects, and pushes them in a
publish round (design C.D). A device either creates the identity or joins
it: joining prints a request that an admin device grants with `grant()`.

Long operations (publish, sync, check_grant) do network I/O; the UI runs
them off the main thread where it can (not in a browser).
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from coulomb.codec import decode, encode
from coulomb.ids import b32, identity_text, object_text, parse_identity, unb32
from coulomb.repo import Repo, RepoError
from coulomb.sync import SyncError
from coulomb.transport import (
    DirTarget,
    Fetcher,
    GitHubTarget,
    HttpFetcher,
    round_fetcher,
)
from microblog.app import App

WEB = sys.platform == "emscripten"


@dataclass
class Post:
    id: str
    author: str
    when: int
    text: str
    mine: bool


def target_from(cfg: dict, request=None):
    """A publish target from settings: {"kind": "github", "repo", "branch",
    "prefix", "token"} or {"kind": "dir", "path"}."""
    if cfg.get("kind") == "github":
        return GitHubTarget(cfg["repo"], cfg.get("branch") or "gh-pages", cfg.get("token"),
                            prefix=cfg.get("prefix", ""), request=request, api=cfg.get("api"))
    if cfg.get("kind") == "dir":
        return DirTarget(cfg["path"])
    raise ValueError("no publish target configured")


class Controller:
    def __init__(self, base: str | Path, fetcher: Fetcher | None = None, github_request=None):
        self.base = Path(base)
        self.dir = self.base / "device"
        self.fetcher = fetcher or HttpFetcher()
        self.github_request = github_request  # tests: an in-memory GitHub
        self._app: App | None = None

    # --- settings and state -------------------------------------------------------------

    @property
    def settings(self) -> dict:
        p = self.base / "app.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def _save(self, **kw):
        self.base.mkdir(parents=True, exist_ok=True)
        s = {**self.settings, **kw}
        p = self.base / "app.json"
        p.write_text(json.dumps(s, indent=1))
        os.chmod(p, 0o600)  # holds the publish token

    def state(self) -> str:
        """"new" (no identity), "waiting" (joined, not granted yet), "ready"."""
        if not (self.dir / "keys.cbor").exists():
            return "new"
        return "ready" if self.settings.get("ready") else "waiting"

    @property
    def app(self) -> App:
        if self._app is None:
            self._app = App(Repo.open(self.dir), self.fetcher)
        return self._app

    @property
    def repo(self) -> Repo:
        return self.app.repo

    def target(self):
        return target_from(self.settings.get("target") or {}, self.github_request)

    def whoami(self) -> dict:
        r = self.repo
        return {"identity": identity_text(r.iid), "location": r.authority.locations[0],
                "device": b32(r.device_key), "admin": r.is_admin, "publisher": r.is_publisher()}

    # --- setting up -------------------------------------------------------------------------

    def create(self, name: str, location: str, target: dict, bio: str | None = None) -> list[str]:
        """A new identity on this device. Returns the recovery keys (hex):
        the user must store them offline -- they are the last resort."""
        if not location.endswith("/"):
            location += "/"
        repo, rec = Repo.new(self.dir, [location], label="first device")
        self._app = App(repo, self.fetcher)
        self._app.set_profile(name, bio)
        self._save(target=target, ready=True)
        return [k.seed.hex() for k in rec]

    def join(self, identity: str, location: str, target: dict, label: str = "phone") -> str:
        """Join an existing identity; returns the request to hand to an admin device."""
        if not location.endswith("/"):
            location += "/"
        iid = parse_identity(identity.strip())
        data = self.fetcher.get(location + "coulomb/identity.cbor", mutable=True)
        if data is None:
            raise SyncError(f"no identity published at {location}")
        repo = Repo.join(self.dir, iid, decode(data), label)
        self._save(target=target, ready=False)
        return b32(encode(repo.device_request()))

    def check_grant(self) -> bool:
        """Joined devices: once granted (and published by the admin), start
        from the latest checkpoint. True when ready."""
        repo = Repo.open(self.dir)
        f = round_fetcher(self.target(), repo.keys.get("locations") or [], self.fetcher)
        repo.refresh_identity(f)
        if not (repo.keys.get("wid") and repo.is_publisher()):
            return False
        repo.bootstrap(f)
        self._app = App(repo, self.fetcher)
        self._save(ready=True)
        return True

    def grant(self, request: str, admin: bool = False) -> str | None:
        """(Admin device.) Grant a joining device and publish the grant.
        With admin=True (the first device only) also returns an admin cert
        for it to install, so it can grant devices itself."""
        req = decode(unb32(request.strip()))
        self.repo.grant_device(req)
        cert = b32(encode(self.repo.issue_admin(req))) if admin else None
        self.publish()
        return cert

    def install_admin(self, cert: str):
        self.repo.install_admin(decode(unb32(cert.strip())))

    # --- everyday --------------------------------------------------------------------------

    def post(self, text: str, publish: bool = True) -> str:
        if not text.strip():
            raise ValueError("empty post")
        eid = self.app.post(text)
        if publish:
            self.publish()
        return object_text(eid)

    def publish(self) -> dict:
        """One publish round: pull other devices, merge, build, render only
        the affected pages, push, confirm (retrying if another device raced)."""
        target = self.target()
        app = self.app
        f = round_fetcher(target, self.repo.authority.locations, self.fetcher)
        rep = self.repo.sync_publish(f, target, render=lambda _r: app.render(), backoff=0 if WEB else 0.05)
        return {"rounds": rep["rounds"], "written": len(rep["last"].get("written", []))}

    def follow(self, identity: str, location: str):
        self.app.follow(parse_identity(identity.strip()), location.strip())

    def sync(self) -> int:
        """Fetch followed accounts; returns how many new entries arrived."""
        reps = self.app.sync()
        return sum(len(getattr(r, "added", ()) or ()) for r in reps.values())

    def timeline(self, n: int = 50) -> list[Post]:
        app = self.app
        out = []
        for e in app.timeline(n):
            rec = e.record or {}
            out.append(Post(object_text(e.id), app.name(e.owner), e.created or 0,
                            str(rec.get("text", "↻ repost")), e.owner == app.me))
        return out


__all__ = ["Controller", "Post", "RepoError", "SyncError", "target_from"]
