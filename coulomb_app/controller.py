"""What the app does, independent of any UI toolkit (tested headless).

One device directory holds the Coulomb repo plus `app.json` (where this
device publishes; no secrets). The signing keys (`device/keys.sealed`) and
the publish token (`secrets.sealed`) are sealed under the device master key
from the platform keystore (`secrets.platform_master`); in a browser the
master key comes from a passphrase, so the device starts "locked" until
`unlock()`. Every device of an identity is a writer and a publisher:
`post()` commits, renders the pages the post affects, and pushes them in a
publish round (design C.D). A device either creates the identity or joins
it: joining prints a request that an admin device grants with `grant()`.

Long operations (publish, sync, check_grant) do network I/O; the UI runs
them off the main thread: a worker thread natively, a Web Worker in a
browser (`webworker`), so calls and results are plain JSON-able values.
"""

from __future__ import annotations

import json
import sys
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
from coulomb.vault import Vault, VaultError, write_atomic
from microblog.app import App

from .models import Post
from .secrets import PassphraseMaster, platform_master

WEB = sys.platform == "emscripten"


def target_from(cfg: dict, request=None):
    """A publish target from settings: {"kind": "github", "repo", "branch",
    "prefix", "token"} or {"kind": "dir", "path"}."""
    if cfg.get("kind") == "github":
        return GitHubTarget(cfg["repo"], cfg.get("branch") or "gh-pages", cfg.get("token"),
                            prefix=cfg.get("prefix", ""), request=request, api=cfg.get("api"))
    if cfg.get("kind") == "dir":
        return DirTarget(cfg["path"])
    raise ValueError("no publish target configured")


class Locked(RuntimeError):
    """The master key isn't available yet (a browser: give the passphrase)."""


class Controller:
    def __init__(self, base: str | Path, fetcher: Fetcher | None = None, github_request=None, master="platform"):
        self.base = Path(base)
        self.dir = self.base / "device"
        self.fetcher = fetcher or HttpFetcher()
        self.github_request = github_request  # tests: an in-memory GitHub
        self.master = platform_master(self.base) if master == "platform" else master
        self._vault: Vault | None = None
        self._app: App | None = None

    # --- settings and state -------------------------------------------------------------

    @property
    def settings(self) -> dict:
        p = self.base / "app.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def _save(self, **kw):
        self.base.mkdir(parents=True, exist_ok=True)
        s = {**self.settings, **kw}
        write_atomic(self.base / "app.json", json.dumps(s, indent=1).encode())

    # --- secrets --------------------------------------------------------------------------

    def vault(self, create: bool = False) -> Vault:
        """The device vault (master key from the platform store). Raises
        Locked when there is no master key here yet (and create is False)."""
        if self._vault is None:
            if self.master is None:
                raise Locked("locked: enter the passphrase")
            key = self.master.load()
            if key is None:
                if not create:
                    raise Locked("no master key on this device")
                key = self.master.create()
            self._vault = Vault(key)
            self._migrate()
        return self._vault

    def _migrate(self):
        """Seal what older versions kept in plaintext: the keys file and a
        token in app.json."""
        Repo.seal_keys(self.dir, self._vault)
        legacy = (self.settings.get("target") or {}).get("token")
        if legacy:
            self._store_target(self.settings["target"])

    def set_passphrase(self, passphrase: str):
        """(Browser.) Protect a new device with a passphrase, before create/join."""
        self.master, self._vault = PassphraseMaster(self.base, passphrase), None

    def unlock(self, passphrase: str):
        """(Browser.) Unlock with the passphrase; a wrong one raises ValueError."""
        master = PassphraseMaster(self.base, passphrase)
        if master.load() is None:  # a device from before passphrases: protect it now
            master.create()
        vault = Vault(master.load())
        try:
            if Repo.keys_sealed(self.dir):
                Repo.read_keys(self.dir, vault)
            elif (self.base / "secrets.sealed").exists():
                vault.unseal((self.base / "secrets.sealed").read_bytes(), b"coulomb-app/secrets")
        except VaultError:
            raise ValueError("wrong passphrase") from None
        self.master, self._vault = master, vault
        self._migrate()

    def secrets(self) -> dict:
        p = self.base / "secrets.sealed"
        if not p.exists():
            return {}
        return json.loads(self.vault().unseal(p.read_bytes(), b"coulomb-app/secrets"))

    def _save_secrets(self, **kw):
        s = {**self.secrets(), **kw}
        write_atomic(self.base / "secrets.sealed", self.vault(create=True).seal(json.dumps(s).encode(),
                                                                              b"coulomb-app/secrets"))

    def _store_target(self, target: dict):
        """Settings keep where to publish; the token goes into the vault."""
        target = dict(target)
        token = target.pop("token", None)
        self._save(target=target)
        if token:
            self._save_secrets(token=token)

    def security(self) -> dict:
        m = self.master
        return {"store": m.kind if m else "locked", "secure": bool(m and m.secure)}

    # --- state ---------------------------------------------------------------------------

    def state(self) -> str:
        """"new" (no identity), "locked" (a browser: passphrase needed),
        "waiting" (joined, not granted yet), "ready"."""
        if not Repo.has_keys(self.dir):
            return "new"
        if self._vault is None:
            try:
                self.vault(create=not Repo.keys_sealed(self.dir))  # plaintext keys from before: seal them
            except Locked:
                return "locked"
        return "ready" if self.settings.get("ready") else "waiting"

    def _open(self) -> Repo:
        return Repo.open(self.dir, vault=self.vault(create=not Repo.keys_sealed(self.dir)))

    @property
    def app(self) -> App:
        if self._app is None:
            self._app = App(self._open(), self.fetcher)
        return self._app

    @property
    def repo(self) -> Repo:
        return self.app.repo

    def target(self):
        self.vault(create=not Repo.keys_sealed(self.dir))  # (migrates a legacy token first)
        cfg = dict(self.settings.get("target") or {})
        if cfg.get("kind") == "github" and not cfg.get("token"):
            cfg["token"] = self.secrets().get("token")
        return target_from(cfg, self.github_request)

    def set_token(self, token: str):
        """Replace the publish token (e.g. after it expired or was rotated)."""
        self._save_secrets(token=token.strip())

    def whoami(self) -> dict:
        r = self.repo
        return {"identity": identity_text(r.iid), "location": r.authority.locations[0],
                "device": b32(r.device_key), "admin": r.is_admin, "publisher": r.is_publisher(),
                **self.security()}

    # --- setting up -------------------------------------------------------------------------

    def create(self, name: str, location: str, target: dict, bio: str | None = None,
               passphrase: str | None = None) -> list[str]:
        """A new identity on this device. Returns the recovery keys (hex):
        the user must store them offline -- they are the last resort.
        `passphrase`: required in a browser (protects the keys there)."""
        if passphrase:
            self.set_passphrase(passphrase)
        if not location.endswith("/"):
            location += "/"
        repo, rec = Repo.new(self.dir, [location], label="first device", vault=self.vault(create=True))
        self._app = App(repo, self.fetcher)
        self._app.set_profile(name, bio)
        self._store_target(target)
        self._save(ready=True)
        return [k.seed.hex() for k in rec]

    def join(self, identity: str, location: str, target: dict, label: str = "phone",
             passphrase: str | None = None) -> str:
        """Join an existing identity; returns the request to hand to an admin device."""
        if passphrase:
            self.set_passphrase(passphrase)
        if not location.endswith("/"):
            location += "/"
        iid = parse_identity(identity.strip())
        data = self.fetcher.get(location + "coulomb/identity.cbor", mutable=True)
        if data is None:
            raise SyncError(f"no identity published at {location}")
        repo = Repo.join(self.dir, iid, decode(data), label, vault=self.vault(create=True))
        self._store_target(target)
        self._save(ready=False)
        return b32(encode(repo.device_request()))

    def check_grant(self) -> bool:
        """Joined devices: once granted (and published by the admin), start
        from the latest checkpoint. True when ready."""
        repo = self._open()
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


__all__ = ["Controller", "Locked", "Post", "RepoError", "SyncError", "target_from"]
