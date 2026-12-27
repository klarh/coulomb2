"""One identity on this client (`Client` holds any number of them).

    profiles/<pid>/
      profile.json     where it publishes (destinations), whether it's ready
      secrets.sealed   destination secrets, sealed under the client's vault
      status.json      the last outcome per destination (rebuildable)
      device/          the Coulomb repo: keys (sealed), store, files

Local first: `post()` only commits on this device; the post is in the
timeline and the device's store at once (in a browser: IndexedDB). What
hasn't reached a destination yet is that destination's journal backlog
(`coulomb.store` keeps one cursor per target), so "pending" survives
restarts with no outbox of its own. `flush()` pushes it out: a publish round
against the home, then the mirrors (see `destinations`).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import shutil
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from chat import Chat, attach
from coulomb import layout, pairing, square_refs
from coulomb.checkpoint import CHECKPOINT_MAX
from coulomb.codec import decode, encode
from coulomb.identity import valid_location
from coulomb.ids import (
    b32,
    identity_text,
    object_text,
    owner_of,
    parse_identity,
    parse_object,
    unb32,
)
from coulomb.repo import SAME, DeviceRevoked, PublishConflict, Repo, RepoError
from coulomb.sync import SyncError, served_by
from coulomb.transport import (
    FetchError,
    FolderTarget,
    HttpError,
    TargetConflict,
    round_fetcher,
)
from coulomb.vault import Vault, VaultError, write_atomic
from microblog.app import App

from . import destinations as dst
from .api import CircleId, IdentityId, ObjectId, api
from .profile_chat import ChatAPI
from .profile_common import (
    _cid,
    _unb64,
    normalize_location,
)
from .profile_gallery import GalleryAPI
from .profile_microblog import MicroblogAPI


def aggregator_info(info: dict) -> dict:
    """The aggregation services a server offers, from its
    /.well-known/coulomb.json."""
    roles = info.get("roles") if isinstance(info, dict) else None
    if not isinstance(roles, dict) or not isinstance(info.get("key"), str):
        raise ValueError("not a Coulomb server")  # noqa: TRY004 -- (shown to people: a bad answer, not a bug)
    out = {"url": info.get("url"), "key": info["key"], "heads": roles.get("heads"), "query": roles.get("query"),
           "cache": (info.get("cache") or "").split("c/{identity}")[0] or None,
           "search": bool(roles.get("query") and (info.get("aggregate") or {}).get("search"))}
    if not (out["heads"] or out["query"] or out["cache"]):
        raise ValueError("that server doesn't aggregate")
    return out


# consent to aggregation (C.A.1): (value, as shown)
AGGREGATE_CHOICES = (("", "Off"), ("index", "Index my posts"), ("serve", "Index and serve copies"))

WEB = sys.platform == "emscripten"


SYNDICATE_THREADS = 4  # (open-web sending, every account's: one run each at a time, on these)
_pool = None


def _spawn(fn):
    """Run `fn` on the process's few syndication threads (network work no account should wait on)."""
    global _pool
    if _pool is None:
        from concurrent.futures import ThreadPoolExecutor

        _pool = ThreadPoolExecutor(max_workers=SYNDICATE_THREADS, thread_name_prefix="syndicate")
    _pool.submit(fn)


SPAWN = None if WEB else _spawn  # (the app with no server: its one thread does it, as before)


def now_ms() -> int:
    return int(time.time() * 1000)


def classify(e: BaseException) -> str:
    """offline (no response; retry when the network is back), auth
    (credentials refused: retrying won't help until they change), missing
    (the repository/bucket isn't there or isn't visible), conflict (other
    devices kept winning the round; retry), occupied (a folder holds files
    that aren't ours: waits for the user), error (anything else)."""
    if isinstance(e, HttpError):
        return {401: "auth", 403: "auth", 404: "missing"}.get(e.status, "error")
    if isinstance(e, DeviceRevoked):
        return "revoked"  # final: this device can't publish for the identity any more
    if isinstance(e, TargetConflict):
        return "occupied"  # files that aren't ours: waits for the user, never retried
    if isinstance(e, FetchError):
        return "offline"
    if isinstance(e, PublishConflict):
        return "conflict"
    return "error"


RETRYABLE = {"offline", "conflict", "error", "waiting"}


def browser_offline() -> bool:
    if not WEB:
        return False
    try:
        import js  # type: ignore[import-not-found]

        return not js.navigator.onLine
    except Exception:  # noqa: BLE001 -- no navigator: assume online and let requests tell
        return False


CONTROLLER_AWAY = "controller.away"  # (in the device folder: its controller opens only with a key given: C.L.6)

PAIR_BRANCH = "coulomb-pairing"  # (a GitHub home's notes between a code's two devices: Profile._mailbox)
MAIL_EVERY_S = 15.0  # (a pairing note: each read is API calls, which a token's devices share)
OWN_EVERY_S = 300  # the identity's other devices' writing: looked for this often (a Pages build takes minutes)
OWN_BACKOFF_MOST_S = 3600  # (failing: twice as long each time, up to this)
log = logging.getLogger("coulomb.sync")

class Profile(ChatAPI, MicroblogAPI, GalleryAPI):
    def __init__(self, client, pid: str):
        self.client, self.pid = client, pid
        self.base = client.base / "profiles" / pid
        self.dir = self.base / "device"
        self._app: App | None = None
        self._ctl_vault = None  # (the controller's key, while an action gives it: `controller_given`)
        self._scanned: dict = {}  # destination -> (what it depends on, journal seq scanned to, publishable paths)

    # --- files -------------------------------------------------------------------------------

    @property
    def settings(self) -> dict:
        p = self.base / "profile.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def _save(self, **kw):
        self.base.mkdir(parents=True, exist_ok=True)
        write_atomic(self.base / "profile.json", json.dumps({**self.settings, **kw}, indent=1).encode())

    @property
    def _aad(self) -> bytes:
        return b"coulomb-app/secrets/" + self.pid.encode()

    def secrets(self) -> dict:
        """{destination id: {field: secret}}."""
        p = self.base / "secrets.sealed"
        if not p.exists():
            return {}
        return json.loads(self.client.vault().unseal(p.read_bytes(), self._aad))

    def _save_secrets(self, s: dict):
        blob = self.client.vault(create=True).seal(json.dumps(s).encode(), self._aad)
        write_atomic(self.base / "secrets.sealed", blob)

    def check_vault(self, vault) -> bool:
        """Whether `vault` opens this identity's sealed files (a passphrase check)."""
        try:
            if Repo.keys_sealed(self.dir):
                Repo.read_keys(self.dir, vault)
            elif (self.base / "secrets.sealed").exists():
                vault.unseal((self.base / "secrets.sealed").read_bytes(), self._aad)
            else:
                return True
        except VaultError:
            return False
        return True

    def migrate(self, vault):
        """Seal what older versions kept in the clear (keys; a token in the
        settings) or under the single-identity format (secrets.v0)."""
        if Repo.has_keys(self.dir):
            Repo.seal_keys(self.dir, vault)
        s = self.settings
        sec = None
        v0 = self.base / "secrets.v0"
        if v0.exists():
            old = json.loads(vault.unseal(v0.read_bytes(), b"coulomb-app/secrets"))
            home = next((d for d in s.get("destinations", ()) if d.get("home")), None)
            sec = self.secrets()
            if home is not None and old.get("token"):
                sec.setdefault(home["id"], {})["token"] = old["token"]
        clean = []
        for d in s.get("destinations", ()):
            pub, secret = dst.split(d)
            if secret:
                sec = sec if sec is not None else self.secrets()
                sec.setdefault(d["id"], {}).update(secret)
            clean.append(pub)
        if sec is not None:
            self._save_secrets(sec)
            self._save(destinations=clean)
            v0.unlink(missing_ok=True)

    def remove_files(self):
        shutil.rmtree(self.base, ignore_errors=True)

    # --- the repo ----------------------------------------------------------------------------

    def state(self) -> str:
        """"waiting" (joined, not granted yet) or "ready"."""
        return "ready" if self.settings.get("ready") else "waiting"

    def _open(self) -> Repo:
        """The repo, its private tier open if the client's is (C.K.4)."""
        vault, private = self.client.vault(), self.client.private_vault(create=True)
        away = {"controller_vault": lambda: self._ctl_vault} if self.controller_kept_away else {}
        try:
            repo = Repo.open(self.dir, vault=vault, private_vault=private, **away)
        except VaultError:
            if private is None or private is SAME:
                raise
            repo = Repo.open(self.dir, vault=vault, private_vault=None, **away)  # (sealed elsewhere: `private_missing`)
        self._keep_out_of_backups(repo)
        if self.client.home_files is not None:
            repo.store.files.home = self.client.home_files(repo.iid)
        return repo

    # --- the controller kept away (C.L.6: a passkey's) -----------------------------------------

    @property
    def controller_kept_away(self) -> bool:
        """Is this device's controller sealed under a key it's given only for an action?"""
        return (self.dir / CONTROLLER_AWAY).exists()

    @contextmanager
    def controller_given(self, key: bytes):
        """The controller's key, for what runs inside (an admin action), then forgotten."""
        self._ctl_vault = Vault(key)
        try:
            yield
        finally:
            self._ctl_vault = None

    def keep_controller_away(self):
        """(Inside `controller_given`.) From now on this device opens its controller only with
        that key, and is no admin otherwise (`Repo.keep_controller_with`)."""
        if self._ctl_vault is None:
            raise ValueError("no key given to keep the controller under")
        if self.controller_kept_away:
            raise ValueError("the controller is kept away already")
        marker = self.dir / CONTROLLER_AWAY
        marker.write_bytes(b"")  # (first: opened again after a crash, it's looked for under the new key)
        try:
            self.repo.keep_controller_with(lambda: self._ctl_vault)
        except BaseException:
            marker.unlink()
            raise

    def _keep_out_of_backups(self, repo: Repo):
        """private/ stays out of platform backups (C.K.4): once per device."""
        d = repo.private_dir
        if d is None or (d / ".no-backup").exists():
            return
        from .secrets import exclude_from_backup

        d.mkdir(parents=True, exist_ok=True)
        exclude_from_backup(d)
        write_atomic(d / ".no-backup", b"", mode=0o644)

    def _tiers(self) -> dict:
        """The vaults a new repo here is made with."""
        private = self.client.private_vault(create=True)
        if private is None:
            from .controller import Locked

            raise Locked("unlock this device first")
        return {"vault": self.client.vault(create=True), "private_vault": private}

    @property
    def app(self) -> App:
        if self._app is None:
            self._app = self._new_app(self._open())
            if self.client.service_net is not None:
                self._app.repo.dm.net = self.client.service_net
        return self._app

    def _new_app(self, repo: Repo) -> App:
        """The identity's app (`coulomb.app.App`) and its parts: microblog (the site, follows), chat
        (messages, groups) read along with it."""
        app = App(repo, self.client.fetcher)
        attach(app)
        for make in self.client.parts:
            app.host.add(make(app.host))
        from gallery import Gallery, unpublish

        if app.host.part(Gallery) is None:  # (turned off: its pages come down; the posts pages don't link to it)
            unpublish(app.host)
        app.host.aggregator = self._aggregator_services()
        return app

    def _aggregator_services(self) -> dict | None:
        """What App.aggregator wants: the chosen aggregator's services, how to call them."""
        a = self.settings.get("aggregator", "default")
        if a == "default":
            a = self.client.aggregator
        if not a:
            return None
        from coulomb.ids import unb32
        from coulomb.services import HttpNet

        key = unb32(a["key"])
        return {"heads": {"url": a["heads"], "key": key} if a.get("heads") else None,
                "query": {"url": a["query"], "key": key} if a.get("query") else None,
                "cache": a.get("cache"), "search": bool(a.get("search")),
                "net": self.client.service_net or HttpNet(timeout=20)}

    @api(needs="read")
    def aggregator(self) -> dict | None:
        """The aggregator this device reads through: {"url", "heads", "query",
        "cache", "own"} (own: chosen here, not the default), or None."""
        own = self.settings.get("aggregator", "default")
        a = self.client.aggregator if own == "default" else own
        return {**a, "own": own != "default"} if a else None

    @api(needs="settings")
    def set_aggregator(self, url: str | None):
        """Read through the aggregator at `url` (its /.well-known/coulomb.json
        says what it offers); "" turns aggregators off; None goes back to the
        default."""
        if url is None:
            self._save(aggregator="default")
        elif not url.strip():
            self._save(aggregator=None)
        else:
            self._save(aggregator=self._discover_aggregator(url.strip()))
        if self._app is not None:
            self._app.host.aggregator = self._aggregator_services()
        return self.aggregator()

    def _discover_aggregator(self, url: str) -> dict:
        import json as _json

        from coulomb.transport import FetchError

        base = url if url.endswith("/") else url + "/"
        if "://" not in base:
            base = "https://" + base
        try:
            info = _json.loads(self.client.fetcher.get(base + ".well-known/coulomb.json", mutable=True))
        except (FetchError, ValueError, TypeError, OSError) as e:
            raise ValueError(f"{base} doesn't answer as a Coulomb server") from e
        return aggregator_info(info)

    @property
    def chat(self) -> Chat:
        return self.app.host.part(Chat)

    @property
    def repo(self) -> Repo:
        return self.app.repo

    def close(self):
        if self._app is not None:
            self._app.repo.close()
            self._app = None

    def summary(self) -> dict:
        s = self.settings
        return {"id": self.pid, "name": s.get("name", ""), "identity": s.get("identity", ""),
                "state": self.state()}

    @api(read_only=True, needs="read")
    def about(self) -> dict:
        """This identity's profile (`coulomb.profiles`): name, bio, picture, and whether others may
        list and index it ("index")."""
        p = self.app.host.profiles.get()
        return {"name": p["name"] or self.settings.get("name", ""), "bio": p["bio"],
                "identity": identity_text(self.repo.iid),
                "avatar": object_text(p["picture"]) if p["picture"] else None, "index": p["index"]}

    @api(read_only=True, needs="read")
    def profile_of(self, identity: IdentityId) -> dict:
        """Anyone's profile, as far as it's known here: {"name" (None if
        unknown), "bio", "identity", "avatar" (their picture, if it's held or
        can be fetched)}."""
        p = self.app.host.profiles.get(identity)
        return {"name": p["name"], "bio": p["bio"], "identity": identity_text(identity),
                "avatar": object_text(p["picture"]) if p["picture"] else None, "index": p["index"],
                "petname": self.app.host.petnames.get(identity)}

    @api(read_only=True, needs="read-private")
    def petname(self, identity: IdentityId) -> str | None:
        """What I call `identity` (`coulomb.petnames`: mine alone, never published), or None."""
        return self.app.host.petnames.get(identity)

    @api(needs="follow")
    def set_petname(self, identity: IdentityId, name: str | None = None):
        """Call `identity` `name` in everything the app shows me (None or "": by their own name)."""
        self.app.host.petnames.set(identity, name.strip() if name and name.strip() else None)

    @api(needs="post")
    def set_profile(self, name: str | None = None, bio: str | None = None, avatar: str | None = None,
                    remove_avatar: bool = False, index: bool | None = None) -> dict:
        """avatar: base64 image data (checked and stripped like any upload). `index`: whether
        others may list and index me (search engines, a server's signed-out pages); None: as it is."""
        self.app.host.profiles.set(name, bio, _unb64(avatar) if avatar else None, remove_avatar,
                                   None if index is None else bool(index))
        if name is not None:
            self._save(name=name.strip())
        return self.about()

    @api(read_only=True, needs="read")
    def whoami(self) -> dict:
        r = self.repo
        return {"id": self.pid, "name": self.settings.get("name", ""), "identity": identity_text(r.iid),
                "location": r.authority.locations[0], "locations": list(r.authority.locations),
                "device": b32(r.device_key), "admin": r.is_admin,
                "publisher": r.is_publisher(), "signing": r.signing, "controller": r._holds_controller}

    # --- setting up --------------------------------------------------------------------------

    def create(self, name: str, location: str, destinations: list[dict], bio: str | None = None,
               shares: int = 1) -> list[str]:
        """`shares`: recovery keys, any one of which recovers (a server standing in keeps one)."""
        repo, rec = Repo.new(self.dir, [location], recovery=shares, label="first device", **self._tiers())
        self._app = self._new_app(repo)
        self._app.set_profile(name, bio)
        self._save(name=name, identity=identity_text(repo.iid), ready=True, destinations=[])
        for d in serving(destinations, location):
            self.add_destination(d)
        return [k.seed.hex() for k in rec]

    def create_hosted(self, name: str, inv: dict, site: str, bio: str | None = None, shares: int = 1) -> list[str]:
        """A new identity whose site is on a content host, from an invite
        (`coulomb.host.parse_invite`): claim the site, and use the server's
        other roles (inbox, prekeys, sequencer: listed in the identity; push:
        this device's)."""
        sites = inv.get("sites") or inv["url"].rsplit("host/", 1)[0] + "s/"
        rec = self.create(name, f"{sites}{site}/", [
            {"kind": "host", "url": inv["url"], "key": b32(inv["key"]), "name": site, "invite": b32(inv["code"]),
             "home": True, "sites": sites}], bio, shares)
        if self.client.service_net is not None:
            self.repo.dm.net = self.client.service_net
        self.target(self._home()).claim()  # now: a used invite or a taken name shows at once
        roles = inv.get("roles") or {}
        svcs = [{"kind": k, "url": roles[k], "key": inv["key"]} for k in ("inbox", "prekeys", "sequencer") if k in roles]
        if svcs:
            self.repo.set_services(svcs)
        if "push" in roles:
            self.repo.dm.set_push({"url": roles["push"], "key": inv["key"]})
        return rec

    def recover(self, iid: bytes, location: str, destinations: list[dict], recovery_key: str):
        """See Client.recover: join, start from the published checkpoint (and
        every published commit), then take over with the recovery key."""
        seed = parse_recovery_key(recovery_key)
        data = self.client.fetcher.get(location + "coulomb/identity.cbor", mutable=True)
        if data is None:
            raise SyncError(f"no identity published at {location}")
        repo = Repo.join(self.dir, iid, decode(data), "recovered device", **self._tiers(),
                         served=served_by(data, location, None, self.client.fetcher))
        signer = repo.recovery_signer(seed)  # before any network work: a wrong key fails fast
        self._save(identity=identity_text(iid), ready=False, destinations=[])
        for d in serving(destinations, location):
            self.add_destination(d)
        app = self._new_app(repo)
        repo.bootstrap(self._home_fetcher(repo), selections=app.own_selections())
        new = repo.take_over([signer])
        self._app = app
        self._save(ready=True, name=self._app.name(repo.iid))
        return [k.seed.hex() for k in new]

    def join(self, iid: bytes, location: str, destinations: list[dict], label: str) -> str:
        data = self.client.fetcher.get(location + "coulomb/identity.cbor", mutable=True)
        if data is None:
            raise SyncError(f"no identity published at {location}")
        repo = Repo.join(self.dir, iid, decode(data), label, **self._tiers(),
                         served=served_by(data, location, None, self.client.fetcher))
        self._save(identity=identity_text(iid), ready=False, destinations=[])
        for d in serving(destinations, location):
            self.add_destination(d)
        return b32(encode(repo.device_request()))

    def _home_fetcher(self, repo: Repo):
        home = self._home()
        if home is None:
            raise dst.DestinationError("no home destination: add the host your site is published from")
        locations = repo.keys.get("locations") or repo.authority.locations
        return _SiteFirst(round_fetcher(self.target(home), locations, self.client.fetcher),
                          self.client.fetcher, locations)

    @api(needs="sync")
    def check_grant(self) -> bool:
        """Joined devices: once granted (and published by the admin), start
        from the latest checkpoint. True when ready."""
        repo = self._open()
        f = self._home_fetcher(repo)
        repo.refresh_identity(f)
        g = repo.authority.writers.get(repo.keys.get("wid")) or {}
        if not (g and (repo.is_publisher() or "scope" in g)):
            repo.store.close()
            return False
        app = self._new_app(repo)
        repo.bootstrap(f, selections=app.own_selections(), resume=True)  # (one cut short before: on from there)
        self._app = app
        if self.client.service_net is not None:
            repo.dm.net = self.client.service_net
        self._save(ready=True, name=self._app.name(repo.iid))
        try:
            self._finish_join()
        except Exception:  # noqa: BLE001, S110 -- the certificate can come later (sync looks again)
            pass
        return True

    @api(needs="devices")
    def grant(self, request: str, admin: bool = False, history: bool = False, box: bool = True) -> str | None:
        """(Admin device.) Grant a joining device; it is published with the
        next flush. With admin=True also returns an admin cert for it.
        history: seal this device's message history to it (C.B.7). box: trust
        it with messages and circles (C.K.2)."""
        req = decode(unb32(request.strip()))
        self.repo.grant_device(req, history=history and box, box=box)
        return b32(encode(self.repo.issue_admin(req))) if admin else None

    @api(needs="devices")
    def install_admin(self, cert: str):
        self.repo.install_admin(decode(unb32(cert.strip())))

    # --- adding a device with one code (coulomb.pairing, C.B.10) -----------------------------

    def _pairings(self) -> dict:
        """{pairing id: {"key", "admin", "history", "at"}} still open (kept sealed)."""
        now = int(time.time() * 1000)
        return {i: p for i, p in (self.secrets().get("_pairings") or {}).items()
                if now - p["at"] < pairing.PAIRING_TTL_MS}

    def _set_pairings(self, pend: dict):
        s = self.secrets()
        s["_pairings"] = pend
        self._save_secrets(s)

    @api(needs="secret")
    def add_device_code(self, admin: bool = False, history: bool = False, box: bool = True,
                        may: list[str] | None = None) -> dict:
        """(Admin device.) A one-time code for a new device: it holds the
        identity, the site address, the home destination with its
        credentials, and a pairing key. `may` (keys of `MAY`; None: it may
        do everything): a limited device, which may write only that (no
        deleting, never admin; messages only if "messages" is among them).
        Returns {"code", "id", "inbox" (whether the new device's request
        comes back by itself)}."""
        if not self.repo.is_admin:
            raise ValueError("only an admin device can add devices")
        if may is not None:
            bad = set(may) - set(MAY)
            if bad or not may:
                raise ValueError(f"may: some of {', '.join(MAY)}")
            box, admin = "messages" in may, False
            scope = {"types": [t for k in MAY if k in may for t in MAY[k]], "delete": False}
        home = self._home()
        if home is None:
            raise dst.DestinationError("publish your site somewhere first (Publish): a new device needs a home")
        key = os.urandom(32)
        pid = b32(pairing.kid(key))
        self._set_pairings({**self._pairings(), pid: {"key": b32(key), "admin": bool(admin), "box": bool(box),
                                                      "history": bool(history), "at": int(time.time() * 1000),
                                                      **({"scope": scope} if may is not None else {})}})
        inbox = self.repo.authority.service("inbox")
        if inbox is not None:  # (enrolled now, if it wasn't: the new device's request goes there)
            try:
                self.repo.dm._own(inbox, "fetch")
            except Exception:  # noqa: BLE001 -- unreachable or not published yet: pasting works anyway
                inbox = None
        mb = self._mailbox()
        if mb is not None:  # (requests for codes no longer open, left by joins given up: gone)
            try:
                stale = [n for n in mb.names() if n.endswith(".request") and n[:-len(".request")] not in self._pairings()]
                if stale:
                    mb.drop(stale)
            except Exception:  # noqa: BLE001, S110 -- left sealed: nobody can read them
                pass
        return {"code": self._code(key), "id": pid, "inbox": inbox is not None or mb is not None}

    def _code(self, key: bytes) -> str:
        home = self._home()
        secret = {k: v for k, v in (self.secrets().get(home["id"]) or {}).items() if k != "invite"}
        cfg = {k: v for k, v in home.items() if k != "id"}
        return pairing.make_code(self.repo.iid, home.get("location") or self.repo.authority.locations[0],
                                 [{**cfg, **secret}], key)

    @api(needs="devices")
    def open_code(self) -> dict | None:
        """The newest add-device code still open, made again ({"id", "code"}), or None: what was
        being shown, after a restart."""
        pend = self._pairings()
        if not pend or self._home() is None:
            return None
        pid = max(pend, key=lambda i: pend[i]["at"])
        return {"id": pid, "code": self._code(unb32(pend[pid]["key"]))}

    @api(needs="devices")
    def admin_out(self, drop: bool = False) -> dict | None:
        """(Admin device, no inbox.) {"label", "cert"}: an admin certificate for a new device, kept
        until it's pasted there (`drop`: it has been)."""
        s = self.secrets()
        if drop and s.pop("_admin_out", None) is not None:
            self._save_secrets(s)
        return s.get("_admin_out")

    def _mailbox(self):
        """(A GitHub home, which has no inbox.) The repository's pairing branch: the code's two
        devices leave each other notes there, read and written through the API (no Pages build: it
        isn't the site's branch). Everything on it is sealed with the code's pairing key, the branch
        is public; it starts as an orphan (no workflows of the site's to run) and goes when empty.
        None for any other home."""
        home = self._home()
        if home is None or home.get("kind") != "github":
            return None
        cfg = {k: v for k, v in home.items() if k not in ("id", "prefix")}
        return dst.build({**cfg, "branch": PAIR_BRANCH}, self.secrets().get(home["id"]), self.client.github_request)

    @api(read_only=True, needs="read")
    def requests_come_back(self) -> bool:
        """Whether a new device's request comes back by itself (an inbox, or the pairing branch)."""
        return self.repo.authority.service("inbox") is not None or self._mailbox() is not None

    def _mail_read(self, mb, path: str) -> bytes | None:
        """(At most every MAIL_EVERY_S a path: a page waiting on a code asks every few seconds, and
        each read is two API calls.)"""
        now, seen = time.time(), self.__dict__.setdefault("_mail_seen", {})
        if path in seen and now - seen[path][0] < MAIL_EVERY_S:
            return seen[path][1]
        try:
            got = mb.read(path)
        except Exception:  # noqa: BLE001 -- out of reach: asked again later
            got = None
        seen[path] = (now, got)
        return got

    @api(needs="devices")
    def cancel_device_code(self, pair_id: str):
        self._set_pairings({i: p for i, p in self._pairings().items() if i != pair_id})
        mb = self._mailbox()
        if mb is not None:
            try:
                mb.drop([f"{pair_id}.request"])
            except Exception:  # noqa: BLE001, S110 -- left sealed: nobody can read it
                pass

    @api(needs="devices")
    def device_requests(self) -> list[dict]:
        """(Admin device.) Requests that came back through the inbox for an
        open code: [{"id", "label", "words", "request"}]. Granting is
        `approve_device`, once you've checked the words match."""
        pend = self._pairings()
        if not pend:
            return []
        dm = self.repo.dm
        dm.fetch_inbox(list(dm.contacts()))
        dm.save()
        keys = {pairing.kid(unb32(p["key"])): (i, unb32(p["key"])) for i, p in pend.items()}
        out, seen = [], set()
        for data in dm.st.get("pair_inbox", []):
            got = pairing.open_item([k for _, k in keys.values()], data)
            req = got and got[1].get("request")
            if not isinstance(req, bytes) or req in seen:
                continue
            seen.add(req)
            out.append({"id": keys[pairing.kid(got[0])][0], **self.inspect_request(b32(req)), "request": b32(req)})
        mb = self._mailbox()
        for i, p in (pend.items() if mb is not None else ()):
            data = self._mail_read(mb, f"{i}.request")
            got = data and pairing.open_item([unb32(p["key"])], data)
            req = got and got[1].get("request")
            if isinstance(req, bytes) and req not in seen:
                seen.add(req)
                out.append({"id": i, **self.inspect_request(b32(req)), "request": b32(req)})
        return out

    @api(needs="devices")
    def inspect_request(self, request: str) -> dict:
        """{"label", "words"} of a device request (pasted, or from the inbox)."""
        raw = unb32(request.strip())
        req = decode(raw)
        if not (isinstance(req, dict) and isinstance(req.get("key"), bytes)):
            raise ValueError("that isn't a device request")  # noqa: TRY004 -- a user's input
        return {"label": str(req.get("label") or "device"), "words": pairing.check_words(raw),
                "emoji": pairing.check_emoji(raw)}

    @api(needs="devices")
    def approve_device(self, pair_id: str, request: str) -> dict:
        """(Admin device.) Grant the device whose request came back for code
        `pair_id`, with what the code was made for (admin, history). An
        admin certificate goes back through the inbox. Returns {"label",
        "cert"}: the certificate only if it couldn't be sent (then paste it)."""
        p = self._pairings().get(pair_id)
        if p is None:
            raise ValueError("that code expired or was cancelled: make a new one")
        info = self.inspect_request(request)
        if p.get("scope"):
            self.repo.grant_device(decode(unb32(request.strip())), scope=p["scope"],
                                   history=p["history"] and p["box"], box=p["box"])
            cert = None
        else:
            cert = self.grant(request, p["admin"], p["history"], p.get("box", True))
        key = unb32(p["key"])
        sent = False
        inbox = self.repo.authority.service("inbox")
        if cert and inbox is not None:
            try:
                self.repo.dm._own(inbox, "submit", {"to": self.repo.iid,
                                                    "item": pairing.seal(key, {"cert": unb32(cert)})})
                sent = True
            except Exception:  # noqa: BLE001 -- unreachable: shown for pasting instead
                sent = False
        published = None
        mb = self._mailbox()
        if mb is not None:  # (the grant out now, then a note on the branch: the new device reads both at once)
            try:
                published = self.flush()["published"]
                mb.put(f"{pair_id}.grant", pairing.seal(key, {"cert": unb32(cert)} if cert else {"done": True}))
                mb.delete(f"{pair_id}.request")
                mb.finish()
                sent = True
            except Exception:  # noqa: BLE001, S110 -- out of reach: the certificate is shown for pasting
                pass
        self._set_pairings({i: p for i, p in self._pairings().items() if i != pair_id})
        dm = self.repo.dm
        dm.st["pair_inbox"] = [d for d in dm.st.get("pair_inbox", []) if pairing.open_item([key], d) is None]
        dm.save()
        if cert and not sent:  # (kept until it's pasted on the new device: admin_out)
            s = self.secrets()
            s["_admin_out"] = {"label": info["label"], "cert": cert}
            self._save_secrets(s)
        out = {"label": info["label"], "cert": None if sent or not cert else cert}
        if published is False:  # (the new device waits for the site to list it: say it isn't yet)
            out["unpublished"] = self.status()["summary"]
        return out

    def send_join_request(self, key: bytes, request: str) -> dict:
        """(New device.) Send our device request back sealed with the code's
        pairing key, through the identity's inbox. Returns {"sent", "words"}."""
        from coulomb.services import HttpNet, call

        raw = unb32(request)
        self._save(joining={"key": b32(key), "at": int(time.time() * 1000), "request": request})
        repo = self._open()
        try:
            inbox = repo.authority.service("inbox")
            sent = False
            if inbox is not None:
                try:
                    call(self.client.service_net or HttpNet(), inbox, "submit",
                         {"to": repo.iid, "item": pairing.seal(key, {"request": raw})})
                    sent = True
                except Exception:  # noqa: BLE001 -- out of reach: the request is shown for pasting
                    sent = False
        finally:
            repo.store.close()
        mb = None if sent else self._mailbox()
        if mb is not None:
            try:
                mb.put(f"{b32(pairing.kid(key))}.request", pairing.seal(key, {"request": raw}))
                sent = mb.finish()
            except Exception:  # noqa: BLE001 -- out of reach: the request is shown for pasting
                sent = False
        self._save(joining={**self.settings["joining"], "sent": sent})
        return {"sent": sent, "words": pairing.check_words(raw), "emoji": pairing.check_emoji(raw)}

    @api(read_only=True, needs="read")
    def joining(self) -> dict | None:
        """(New device, not granted yet.) {"request", "sent", "words", "emoji"}: what it showed after
        joining, again after a restart."""
        j = self.settings.get("joining")
        if not j or not j.get("request"):
            return None
        raw = unb32(j["request"])
        return {"request": j["request"], "sent": bool(j.get("sent")), "words": pairing.check_words(raw),
                "emoji": pairing.check_emoji(raw)}

    @api(needs="sync")
    def join_check(self) -> str:
        """(New device.) Look now: "granted" (set up), "approved" (the other device approved it,
        but the site doesn't list this one yet: that device hasn't published), or "waiting"."""
        if self.check_grant():
            return "granted"
        j = self.settings.get("joining") or {}
        mb = self._mailbox() if j.get("key") else None
        if mb is not None:
            key = unb32(j["key"])
            data = mb.read(f"{b32(pairing.kid(key))}.grant")
            if data and pairing.open_item([key], data):
                return "approved"
        return "waiting"

    def forget_join(self):
        """(New device, giving up.) Its request off the pairing branch."""
        j = self.settings.get("joining") or {}
        mb = self._mailbox() if j.get("key") else None
        if mb is not None:
            mb.drop([f"{b32(pairing.kid(unb32(j['key'])))}.request"])

    def _finish_join(self):
        """(New device, once granted.) Pick up an admin certificate the
        granting device sent back, if any; stop looking after a while."""
        j = self.settings.get("joining")
        if not j or not self.repo.keys.get("wid"):
            return
        key = unb32(j["key"])
        dm = self.repo.dm
        dm.fetch_inbox(list(dm.contacts()))
        for data in list(dm.st.get("pair_inbox", [])):
            got = pairing.open_item([key], data)
            if got and isinstance(got[1].get("cert"), bytes):
                self.repo.install_admin(decode(got[1]["cert"]))
                j = None
                break
        dm.st["pair_inbox"] = [d for d in dm.st.get("pair_inbox", []) if pairing.open_item([key], d) is None]
        dm.save()
        mb = self._mailbox() if j is not None else None
        if mb is not None:
            name = f"{b32(pairing.kid(key))}.grant"
            data = mb.read(name)
            got = data and pairing.open_item([key], data)
            if got:
                if isinstance(got[1].get("cert"), bytes):
                    self.repo.install_admin(decode(got[1]["cert"]))
                mb.drop([name])  # (and the branch, when it was the last)
                j = None
        if j is None or int(time.time() * 1000) - j["at"] > pairing.PAIRING_TTL_MS:
            self._save(joining=None)

    # --- destinations ------------------------------------------------------------------------

    @api(read_only=True, needs="read")
    def destinations(self) -> list[dict]:
        return list(self.settings.get("destinations", ()))

    def _home(self) -> dict | None:
        return next((d for d in self.destinations() if d.get("home")), None)

    def _find(self, dest_id: str) -> dict:
        for d in self.destinations():
            if d["id"] == dest_id:
                return d
        raise dst.DestinationError(f"no destination {dest_id}")

    def target(self, d: dict):
        dm = self.repo.dm if self._app is not None else None
        return dst.build(d, self.secrets().get(d["id"]), self.client.github_request,
                         owner=self.settings.get("identity") or identity_text(self.repo.iid),
                         folders=self.client.folders, signer=dm and dm._signer,
                         net=self.client.service_net or (dm and dm._net()))

    def _check_folder(self, d: dict):
        """Refuse folders that would put other things at risk: the whole
        drive or home folder, the app's own data, another identity's site,
        or (unless adopting) a folder that already has files."""
        root = Path(d["path"]).expanduser()
        if not root.is_absolute():
            raise dst.DestinationError("give the folder's full path")
        r, home, base = root.resolve(), Path.home().resolve(), self.client.base.resolve()
        if r == Path(r.anchor) or r == home:
            raise dst.DestinationError(f"{r} is too broad: give the site a folder of its own")
        if r == base or base in r.parents or r in base.parents:
            raise dst.DestinationError("choose a folder outside the app's own data")
        d["path"] = str(root)
        try:
            info = FolderTarget.inspect(r)
        except TargetConflict as e:
            raise dst.DestinationError(str(e)) from None
        mine = self.settings.get("identity")
        if info["state"] == "claimed" and info["owner"] != mine:
            raise dst.DestinationError(f"{r} holds the site of another identity ({info['owner']})")
        if info["state"] == "occupied" and not d.get("adopt"):
            more = ", …" if info["more"] else ""
            raise dst.DestinationError(
                f"{r} already has files ({', '.join(info['sample'])}{more}). Choose an empty folder, or allow "
                "using it: files already there are backed up to .coulomb-backup before they're replaced.")

    @api(needs="secret")
    def add_destination(self, cfg: dict) -> str:
        """Add a destination (secrets included; they are sealed). The first
        one becomes the home; `home=True` moves the home to it. With
        `list: True`, the address it serves (`location`) also becomes one of
        the identity's site addresses (an admin device only)."""
        listing = bool(cfg.get("list"))
        d = dst.normalize(cfg)
        ds = self.destinations()
        if not ds:
            d["home"] = d["required"] = True
        names = {dst.build(x).name for x in ds}
        if dst.build(d).name in names:
            raise dst.DestinationError(f"already publishing to {dst.describe(d)}")
        if d["kind"] == "dir":
            self._check_folder(d)
        canon = self._canonical()
        if listing:
            if not d.get("location"):
                raise dst.DestinationError("give the site address it serves")
            self._require_admin()
        if d["home"] and canon is not None and d.get("location") and d["location"] not in canon and not listing:
            raise dst.DestinationError("the home must serve one of your site addresses")
        if ds and canon is not None and not self.repo.store.anchor_complete(self.repo.iid):
            raise dst.DestinationError(
                "this device joined from a checkpoint and holds only part of your site, so it can't fill a "
                "new destination: add it on a device that holds everything, e.g. the one that created it")
        pub, secret = dst.split(d)
        if pub["home"]:
            for x in ds:
                x["home"] = False
        if secret:
            sec = self.secrets()
            sec[d["id"]] = secret
            self._save_secrets(sec)
        self._save(destinations=[*ds, pub])
        if listing and d["location"] not in canon:
            self.add_location(d["location"])
        return d["id"]

    @api(needs="secret")
    def update_destination(self, dest_id: str, changes: dict) -> None:
        """Change a destination's settings or secrets (e.g. a new token),
        `required`, or make it the home (`home: True`)."""
        ds = self.destinations()
        old = self._find(dest_id)
        merged = dst.normalize({**old, **self.secrets().get(dest_id, {}), **changes, "id": dest_id,
                                "home": changes.get("home", old["home"])})
        if old["home"] and not merged["home"]:
            raise dst.DestinationError("make another destination the home instead")
        if merged["kind"] == "dir" and (merged["path"] != old.get("path") or merged.get("adopt") != old.get("adopt")):
            self._check_folder(merged)
        canon = self._canonical()
        if merged["home"] and canon is not None and self._serves(merged, canon) not in canon:
            raise dst.DestinationError("the home must serve one of your site addresses")
        pub, secret = dst.split(merged)
        if dst.build(pub).name != dst.build(old).name and self.state() == "ready":
            with self.repo.store.tx():  # a new place starts with a full listing
                self.repo.store.drop_target(dst.build(old).name)
        out = []
        for x in ds:
            if x["id"] == dest_id:
                out.append(pub)
            else:
                out.append({**x, "home": x["home"] and not pub["home"]})
        sec = self.secrets()
        sec[dest_id] = secret
        self._save_secrets(sec)
        self._save(destinations=out)
        self._set_status(dest_id, None)

    @api(needs="settings")
    def remove_destination(self, dest_id: str) -> None:
        """Stop publishing there (nothing on the host is deleted)."""
        d = self._find(dest_id)
        rest = [x for x in self.destinations() if x["id"] != dest_id]
        if d["home"] and rest:
            raise dst.DestinationError("make another destination the home before removing this one")
        if Repo.has_keys(self.dir) and self.state() == "ready":
            with self.repo.store.tx():
                self.repo.store.drop_target(dst.build(d).name)
        sec = self.secrets()
        if sec.pop(dest_id, None) is not None:
            self._save_secrets(sec)
        if d["kind"] == "webdir":  # the shadow copy goes; the folder itself is untouched
            shutil.rmtree(self.client.folders / dest_id, ignore_errors=True)
            (self.client.folders / f"{dest_id}.outbox").unlink(missing_ok=True)
        self._save(destinations=rest)
        self._set_status(dest_id, None)

    # --- site addresses (the identity's canonical locations) ---------------------------------

    def _canonical(self) -> list[str] | None:
        """The identity's canonical locations, primary first (None before
        this device is granted: it doesn't hold a usable authority yet)."""
        if self.state() != "ready":
            return None
        return list(self.repo.authority.locations)

    @staticmethod
    def _serves(d: dict, canon: list[str]) -> str | None:
        """The address a destination serves (a home from before addresses
        were tracked serves the primary)."""
        return d.get("location") or (canon[0] if d.get("home") and canon else None)

    def _require_admin(self, what: str = "change your site addresses"):
        if not self.repo.is_admin:
            raise PermissionError(f"only an admin device can {what}")

    @api(read_only=True, needs="read")
    def locations(self) -> list[dict]:
        """The identity's site addresses (primary first), each with the
        destinations on this device that serve it, then retired addresses
        some destination still serves: [{"url", "primary", "canonical",
        "destinations": [{"id", "label", "home"}]}]."""
        canon = self._canonical() or []
        served: dict[str, list[dict]] = {}
        for d in self.destinations():
            u = self._serves(d, canon)
            if u:
                served.setdefault(u, []).append({"id": d["id"], "label": dst.describe(d), "home": d["home"]})
        out = [{"url": u, "primary": i == 0, "canonical": True, "destinations": served.pop(u, [])}
               for i, u in enumerate(canon)]
        out += [{"url": u, "primary": False, "canonical": False, "destinations": ds} for u, ds in served.items()]
        return out

    def _set_locations(self, locs: list[str]):
        self._require_admin()
        self.repo.set_locations(locs)  # a new authority revision: published with the next flush
        self.app.store.set_config("microblog.base_url", locs[0])  # absolute links use the primary

    @api(needs="settings")
    def add_location(self, url: str, primary: bool = False):
        """Add a site address (an admin device). It should be served by one
        of your destinations (here or on another device) before readers are
        sent there; the new list is published with the next flush."""
        url = normalize_location(url)
        if not valid_location(url):
            raise ValueError(f"{url} isn't a usable site address (https://…/)")
        canon = self._canonical() or []
        if url in canon:
            raise ValueError("already one of your site addresses")
        self._set_locations([url, *canon] if primary else [*canon, url])

    @api(needs="settings")
    def remove_location(self, url: str):
        """Retire a site address. Destinations serving it keep getting
        updates (so old links still find you and learn the new addresses)
        until you remove them."""
        canon = self._canonical() or []
        if url not in canon:
            raise ValueError("not one of your site addresses")
        if len(canon) == 1:
            raise ValueError("an identity needs at least one site address")
        home = self._home()
        if home is not None and self._serves(home, canon) == url:
            raise dst.DestinationError("your home serves this address: make another destination the home first")
        self._set_locations([u for u in canon if u != url])

    @api(needs="settings")
    def set_primary_location(self, url: str):
        """Make `url` the primary address: shown first, preferred by readers,
        used for absolute links on your site."""
        canon = self._canonical() or []
        if url not in canon:
            raise ValueError("not one of your site addresses")
        if canon[0] != url:
            self._set_locations([url, *[u for u in canon if u != url]])

    # --- local-first publishing --------------------------------------------------------------

    def _status_file(self) -> dict:
        p = self.base / "status.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def _set_status(self, dest_id: str, outcome: dict | None):
        st = self._status_file()
        if outcome is None:
            st.pop(dest_id, None)
        else:
            prev = st.get(dest_id, {})
            if outcome.get("error"):
                outcome = {**prev, **outcome, "failures": prev.get("failures", 0) + 1}
            st[dest_id] = outcome
        write_atomic(self.base / "status.json", json.dumps(st).encode(), mode=0o644)

    def _pending(self, d: dict) -> int | None:
        """How many publishable paths haven't reached destination `d` (None:
        it has never been published to, so everything)."""
        store, repo = self.repo.store, self.repo
        t = dst.build(d)
        name = t.name
        cursor = store.target_cursor(name)
        if cursor is None:
            return None
        # Only what's new in the journal is looked at: what was looked at before (since the
        # cursor) is remembered, unless what decides publishability changed meanwhile.
        subs = hashlib.sha256(b"".join(i + b for i, b in store.q("SELECT id, body FROM subs ORDER BY id"))).digest()
        key = (cursor, repo.is_publisher(), repo.is_admin, subs)
        was = self._scanned.get(name)
        upto, found = (was[1], set(was[2])) if was and was[0] == key else (cursor, set())
        top = store.q1("SELECT MAX(seq) FROM journal")[0] or 0
        check = repo.publishable_check()
        found |= {p for (p,) in store.q("SELECT DISTINCT path FROM journal WHERE seq>? AND seq<=?", upto, top)
                  if p not in found and check(p)}
        self._scanned[name] = (key, top, frozenset(found))
        n = len(found)
        if d["kind"] == "webdir":  # in the shadow copy, not yet in the folder itself
            from .webfolder import queued

            n += len(queued(self.client.folders, d["id"]))
        if n == 0 and getattr(t, "one_commit", False):  # (deletions owed a while: on their own)
            n = repo.deletes_due(name, t.deletes_wait)
        return n

    @api(read_only=True, needs="read")
    def status(self) -> dict:
        """Where this identity's changes stand, without touching the network:
        per destination its backlog and last outcome, plus a one-line
        summary for the UI. `published`: every required destination is
        caught up (optional mirrors don't count)."""
        if self.state() != "ready":
            return {"published": False, "pending": False, "retry": False, "destinations": [],
                    "summary": "Waiting for a grant from another device"}
        last = self._status_file()
        rows = []
        for d in self.destinations():
            n = self._pending(d)
            rows.append({"id": d["id"], "kind": d["kind"], "label": dst.describe(d), "home": d["home"],
                         "required": d["required"], "pending": n is None or n > 0, "backlog": n,
                         **{k: last.get(d["id"], {}).get(k) for k in ("last_ok", "error", "error_kind")}})
        behind = [r for r in rows if r["required"] and r["pending"]]
        published = bool(rows) and not behind
        stuck = [r for r in behind if r["error_kind"]]
        if not rows:
            summary = "Saved on this device only: no destination yet"
        elif published:
            optional = [r for r in rows if r["pending"] and r["error"]]
            summary = "Published" + (f" ({optional[0]['label']}: {optional[0]['error']})" if optional else "")
        elif stuck:
            r = stuck[0]
            why = {"offline": "offline", "auth": "credentials refused", "missing": "not found",
                   "permission": "allow access to the folder", "revoked": "this device was revoked",
                   "occupied": "the folder holds other files",
                   "waiting": "waiting for the home"}.get(r["error_kind"], r["error"])
            summary = f"Saved on this device; not yet on {r['label']} ({why})"
        else:
            summary = "Saved on this device; publishing…"
        retry = bool(behind) and all((r["error_kind"] or "error") in RETRYABLE for r in behind)
        return {"published": published, "pending": bool(behind), "retry": retry, "destinations": rows,
                "summary": summary}

    def flush(self) -> dict:
        """Push what's pending: a publish round against the home (pull other
        devices, merge, build, render the affected pages, compare-and-swap
        the head, confirm), then each mirror that is behind. Failures are
        recorded per destination, never raised; returns `status()`."""
        if self.state() != "ready":
            return self.status()
        home = self._home()
        if home is None:
            return self.status()
        offline = browser_offline()
        if not self.repo.is_publisher():  # (a limited device: only its own writer's files; publishing
            if self._pending(home) != 0:  # devices pull them and build the site)
                self._attempt(home, offline, lambda: self.repo.publish(self.target(home)))
            return self.status()
        home_ok = True
        if self._pending(home) != 0:
            home_ok = self._attempt(home, offline, lambda: self._round(home))
            if home_ok:  # what we wrote is out: wake the people it's for
                try:
                    self.repo.dm.wake_pending()
                except Exception:  # noqa: BLE001, S110 -- a wake-up is only a hint; they'll poll
                    pass
                self.ping_relays()
        if home_ok and self._pending(home) == 0:
            self.chat.rooms.announce()  # (what I said in rooms is on my site now: point the rooms at it)
            try:
                self.app.syndicate(spawn=SPAWN)  # (open-web pings and webmentions, when turned on)
            except Exception:  # noqa: BLE001, S110 -- best effort; never fails a publish
                pass
        for d in self.destinations():
            if d["home"] or self._pending(d) == 0:
                continue
            if not home_ok:  # mirrors only ever get confirmed state
                self._set_status(d["id"], {"error": "waiting for the home", "error_kind": "waiting",
                                           "at": now_ms()})
                continue
            self._attempt(d, offline, lambda d=d: self.repo.publish(self.target(d)))
        return self.status()

    def ping_relays(self) -> int:
        """Tell the head relays this identity names (`coulomb.heads` services) that it published:
        the head's seq, once each, so a relay looks until its host serves it (a GitHub Pages build
        is a minute or so behind the commit) and wakes the servers reading it. Best effort: a
        relay that isn't told finds out at its next check. How many were told."""
        relays = [s for s in self.repo.authority.services if s["kind"] == "coulomb.heads"]
        cp = self.repo.store.latest_checkpoint(self.repo.iid, "mine")[0] if relays else None
        if cp is None or cp["seq"] <= (self.repo.store.get_meta("relays_pinged") or 0):
            return 0
        from coulomb.services import HttpNet, call

        net, told = self.client.service_net or HttpNet(timeout=10), 0
        for s in relays:
            try:
                told += bool(call(net, {"url": s["url"], "key": s["key"]}, "ping",
                                  {"iid": self.repo.iid, "seq": cp["seq"]}))
            except Exception:  # noqa: BLE001, S112 -- a hint; the relay checks anyway
                continue
        self.repo.store.set_meta("relays_pinged", cp["seq"])
        return told

    @api(read_only=True, needs="read")
    def relay(self) -> str | None:
        """The head relay this identity names, if any (its address)."""
        return next((s["url"] for s in self.repo.authority.services if s["kind"] == "coulomb.heads"), None)

    @api(needs="settings")
    def set_relay(self, url: str | None) -> str | None:
        """Name a server's head relay in this identity (`url`: the server's address; "" or None:
        none), so servers reading it hear at once when this publishes -- the server carries it
        once enough of its accounts follow it."""
        import json as _json

        from coulomb.ids import unb32

        keep = [s for s in self.repo.authority.services if s["kind"] != "coulomb.heads"]
        if url and url.strip():
            base = url.strip()
            if "://" not in base:
                base = "https://" + base
            base = base.split("/.well-known/")[0].rstrip("/") + "/"
            try:
                info = _json.loads(self.client.fetcher.get(base + ".well-known/coulomb.json") or b"null")
                heads, key = info["roles"]["heads"], unb32(info["key"])
            except (ValueError, KeyError, TypeError, FetchError):
                raise ValueError("No relay found there.") from None
            keep.append({"kind": "coulomb.heads", "url": heads, "key": key})
        self.repo.set_services(keep)
        self.repo.store.set_meta("relays_pinged", 0)
        return self.relay()

    def _attempt(self, d: dict, offline: bool, fn) -> bool:
        if offline:
            self._set_status(d["id"], {"error": "offline", "error_kind": "offline", "at": now_ms()})
            return False
        try:
            fn()
        except Exception as e:  # noqa: BLE001 -- recorded and shown; the change stays pending
            self._set_status(d["id"], {"error": str(e)[:300], "error_kind": classify(e), "at": now_ms()})
            return False
        self._set_status(d["id"], {"last_ok": now_ms()})
        return True

    def _round(self, home: dict):
        target = self.target(home)
        app = self.app
        f = round_fetcher(target, self.repo.authority.locations, self.client.fetcher)
        done = self.repo.sync_publish(f, target, render=lambda _r: app.host.render(), backoff=0 if WEB else 0.05)
        self.repo.store.leave_at_home(done["written"])  # (when it has a home to read them from)

    # --- everyday ----------------------------------------------------------------------------

    # --- circles (C.C) -------------------------------------------------------------------

    @api(read_only=True, needs="read-private")
    def circles(self, kind: str | None = "posts") -> list[dict]:
        """[{"id", "name", "kind", "status", "members", "admin", "locked"}]."""
        return [{**{k: v for k, v in c.items() if k != "cid"}, "id": c["cid"].hex()}
                for c in self.repo.circles.list() if kind is None or c["kind"] == kind]

    @api(read_only=True, needs="read-private")
    def spaces(self) -> list[dict]:
        """The spaces I'm in, each with its own feed and chat: the circles of posts (closed) and
        the squares (open, design C.SQ): [{"id", "name", "kind": "circle" | "square", "unread"
        (in its chat)}]; circles first, then squares, each as made or joined."""
        cc = self.chat.circle_chats
        out = [{"id": c["id"], "name": c["name"], "kind": "circle", "unread": cc.unread("circle-" + c["id"])}
               for c in self.circles() if c["status"] == "in"]
        return out + [{"id": s["id"], "name": s["name"], "kind": "square", "unread": s["unread"]}
                      for s in self.squares()]

    # --- squares (C.SQ): open communities, on public rooms --------------------------------

    @api(read_only=True, needs="read")
    def squares(self) -> list[dict]:
        """The squares I'm in (read once joined): [{"id", "name", "about", "code", "owner", "mod",
        "unread" (in its chat)}]."""
        r, out = self.chat.rooms, []
        for rid in r.squares():
            rec = r.room(rid) or {}
            out.append({"id": object_text(rid), "name": rec.get("name", ""), "about": rec.get("about", ""),
                        "code": r.code(rid), "owner": identity_text(owner_of(rid)), "mod": r.is_mod(rid),
                        "unread": r.summary(rid)["new"]})
        return out

    @api(needs="message")
    def create_square(self, name: str, about: str = "", listed: bool = True) -> dict:
        """An open community (design C.SQ): anyone can read it, anyone who joins can post in it,
        and its team (me, and whoever I and they name) keeps it. Ordered and listed by my
        sequencer if I have one; else read from its people's sites, posting by being added."""
        rid = self.chat.rooms.create(name, about, bool(listed), square=True)
        self.app.show_square(rid)  # (my squares have pages on my site: read with no app)
        return {"id": object_text(rid)}

    @api(needs="settings")
    def show_square(self, rid: ObjectId, on: bool = True):
        """Give a square pages on my site, so it's read there with no app (design C.SQ), or stop."""
        self.app.show_square(rid, bool(on))

    @api(read_only=True, needs="read")
    def listed_squares(self) -> list[dict]:
        """The squares my sequencer lists: [{"id", "code", "name", "about", "owner", "at", "joined"}]."""
        joined = self.chat.rooms.joined()
        return [{"id": object_text(x["room"]), "code": x["code"], "name": x["name"], "about": x["about"],
                 "owner": identity_text(x["owner"]), "at": x["at"], "joined": x["room"] in joined}
                for x in self.chat.rooms.listed() if x.get("square")]

    @api(read_only=True, needs="read")
    def square(self, rid: ObjectId) -> dict:
        """{"id", "name", "about", "code", "owner", "ready", "mine", "mod", "admin", "admins",
        "mods" (the team but its owner: [{"identity", "name", "admin"}]), "banned", "people"
        (the team's to see: who has posted or said something), "static", "member", "members"}."""
        r = self.chat.rooms
        joined = rid in r.joined()
        if not joined and rid not in r.peeking():
            raise ValueError("you're not in that square")
        rec = r.room(rid) or {}
        if rec and not rec.get("square"):
            raise ValueError("that's a room, not a square")
        me, name = self.repo.iid, self.app.shown_name

        def who(iids, admins=()):
            return sorted(({"identity": identity_text(i), "name": name(i) or "", "admin": i in admins} for i in iids),
                          key=lambda x: (not x["admin"], x["name"].lower(), x["identity"]))

        mods, admins = (r.mods(rid), r.admins(rid)) if rec else ({}, {})
        mod = me in mods
        banned = r.moderation(rid)[1] if rec else set()
        static = bool(rec) and not r.sequenced(rid)
        members = r.members(rid) if static else {}
        return {"id": object_text(rid), "name": rec.get("name", ""), "about": rec.get("about", ""),
                "code": r.code(rid), "owner": identity_text(owner_of(rid)), "ready": bool(rec),
                "listed": rec.get("listed", True) is not False, "mine": owner_of(rid) == me, "mod": mod,
                "admin": me in admins, "mods": who(set(mods) - {owner_of(rid)}, admins),
                "banned": who(banned) if mod else [],
                "people": who(set(r.people(rid)) - set(mods) - banned - {me}) if mod else [],
                "static": static, "member": me in members, "members": who(members),
                "shown": rid in self.app.squares_shown(), "joined": joined}

    @api(read_only=True, needs="read")
    def square_refs(self, text: str) -> dict:
        """Which squares a draft's +names would mean: {name: [room, site]} (as square_refs.shown)."""
        got = square_refs.resolve(text, lambda: square_refs.known(self.app.host))
        return square_refs.shown({square_refs.FIELD: {k: list(v) for k, v in got.items()}})

    @api(read_only=True, needs="read")
    def square_options(self, prefix: str) -> list:
        """Which squares a +name being typed may mean (a compose box's suggestions):
        [{"name", "shown", "insert"}], those whose names start with it, by name."""
        q = square_refs.key(prefix) or "".join(ch for ch in prefix.casefold() if ch.isalnum())
        names = {}
        for name, _ in square_refs.known(self.app.host).values():
            if (k := square_refs.key(name)) and k.startswith(q):
                names.setdefault(k, []).append(name)
        got = sorted((ns[0], k) for k, ns in names.items() if len(ns) == 1)  # (two answering to one: neither)
        return [{"name": name, "shown": "+" + k, "insert": "+" + k + " "} for name, k in got[:8]]

    @api(needs="read")
    def peek_square(self, code: str) -> dict:
        """Read a square without joining it, by its address (design C.SQ): this device reads it
        until it's joined or not looked at for a week; {"id", "ready" (read already)}."""
        r = self.chat.rooms
        rid = r.peek(code)
        return {"id": object_text(rid), "ready": r.room(rid) is not None}

    @api(needs="message")
    def join_square(self, code: str) -> dict:
        return {"id": object_text(self.chat.rooms.join(code))}

    @api(needs="message")
    def leave_square(self, rid: ObjectId):
        self.chat.rooms.leave(rid)

    @api(needs="message")
    def square_hide(self, rid: ObjectId, item: ObjectId, on: bool = True):
        """(Its team.) Hide a post, a reply or a message in a square, for everyone, or show it again."""
        self.chat.rooms.hide(rid, item, bool(on))

    @api(needs="message")
    def square_ban(self, rid: ObjectId, identity: IdentityId, on: bool = True):
        self.chat.rooms.ban(rid, identity, bool(on))

    @api(needs="message")
    def square_mod(self, rid: ObjectId, identity: IdentityId, on: bool = True, admin: bool = False):
        """(Its team.) Name someone to it (`admin`: an admin, as the owner and admins can), or take
        them off it: whoever only they named goes too (coulomb.standing)."""
        self.chat.rooms.set_mod(rid, identity, bool(on), bool(admin))

    @api(read_only=True, needs="read")
    def square_of(self, eid: str) -> str | None:
        """The square a public post or picture post held is in (None: none)."""
        from gallery import Gallery

        try:
            oid = parse_object(eid)
        except ValueError:
            return None
        g = self.app.host.part(Gallery)
        rid = self.app.squares.of(oid) or (g.square_of(oid) if g is not None else None)
        return object_text(rid) if rid else None

    @api(read_only=True, needs="read-private")
    def circle_of(self, eid: str) -> str | None:
        """The circle a post is sealed to (None: public)."""
        try:
            cid = self.app.circle_posts.of(parse_object(eid))
        except ValueError:
            return None
        return cid.hex() if cid else None

    @api(read_only=True, needs="read-private")
    def circle(self, cid: str) -> dict:
        """{"id", "name", "kind", "status", "rotate", "me_admin", "members": [{"identity", "name", "admin", "me"}]}."""
        r = self.repo.circles.roster(_cid(cid))
        admins, app = set(r["admins"]), self.app
        members = [{"identity": identity_text(i), "name": app.shown_name(i) or "", "admin": i in admins, "me": i == app.me}
                   for i in r["members"]]
        members.sort(key=lambda m: (not m["admin"], m["name"].lower(), m["identity"]))
        return {"id": cid, "name": r["name"], "kind": r["kind"], "status": r["status"], "rotate": r["rotate"],
                "me_admin": r["me_admin"], "members": members, "log": r["log"] is not None,
                "log_offered": self.repo.authority.service("sequencer") is not None}

    @api(needs="message")
    def circle_create(self, name: str, kind: str = "posts") -> str:
        if not name.strip():
            raise ValueError("give it a name")
        return self.repo.circles.create(name.strip(), kind).hex()

    @api(needs="message")
    def circle_add(self, cid: str, identities: list[str], admin: bool = False, history: bool = True):
        iids = [parse_identity(i.strip()) for i in identities if i.strip()]
        self.repo.circles.add(_cid(cid), iids, admin, history)
        self._invite(cid, iids)

    def _invite(self, cid: str, iids):
        """Tell those added, by their inbox: if they don't follow me they'd never see it."""
        from coulomb.dm import CIRCLE_INVITE, DMError

        name = self.repo.circles.roster(_cid(cid))["name"]
        for iid in iids:
            try:
                self.repo.dm.send(iid, {"type": CIRCLE_INVITE, "circle": cid, "name": name,
                                        "loc": self.repo.authority.locations[0]})
            except (DMError, IndexError):
                pass  # (added all the same: it shows once they follow me)

    @api(read_only=True, needs="read-private")
    def circle_invites(self) -> list[dict]:
        """[{"id", "name", "identity", "by"}]: circles I was added to and can't see yet."""
        have = {c["id"] for c in self.circles(None)}
        return [{"id": cid, "name": v["name"], "identity": identity_text(v["from"]),
                 "by": self.app.shown_name(v["from"]) or ""}
                for cid, v in self.repo.dm.st.get("circle_invites", {}).items() if cid not in have]

    @api(needs="message")
    def circle_join(self, cid: str):
        """Accept: follow who added me (privately) and take the circle's welcome."""
        v = self.repo.dm.st.get("circle_invites", {}).get(cid)
        if v is None:
            raise ValueError("no such invite")
        self.app.follow(v["from"], v["loc"], public=False)
        self.sync()

    @api(needs="message")
    def circle_remove(self, cid: CircleId, identity: IdentityId):
        self.repo.circles.remove(cid, [identity])

    @api(needs="message")
    def circle_admin(self, cid: CircleId, identity: IdentityId, on: bool):
        self.repo.circles.set_admin(cid, identity, on)

    @api(needs="message")
    def circle_rotation(self, cid: CircleId, ms: int):
        self.repo.circles.set_rotation(cid, int(ms))

    @api(needs="message")
    def circle_log(self, cid: CircleId, on: bool = True):
        """(Admins.) Whether the circle uses a log service (C.G.5): the one this identity lists
        (its sequencer), for one order of roster steps, wake-ups and word of new posts. Members
        who can't reach it lose nothing: everything is on the sites too."""
        svc = self.repo.authority.service("sequencer") if on else None
        if on and svc is None:
            raise ValueError("this identity lists no log service")
        self.repo.circles.set_log(cid, {"url": svc["url"], "key": svc["key"]} if svc else None)

    @api(needs="message")
    def circle_leave(self, cid: CircleId):
        self.repo.circles.leave(cid)
        self.repo.circles.forget(cid)

    # --- the site's views (the same data the static pages are rendered from) --------------

    # (a server's moderation, set by the web front end: callable(object id) -> whether the
    # server doesn't carry it, so it isn't shown, whoever holds a copy; coulomb.moderation.
    # `withheld`: callable(object id) -> the decision's reason, or None. Authors are still
    # shown their own, with the reason)
    hidden = None
    withheld = None

    def _withheld(self, oid: bytes) -> str | None:
        return self.withheld(oid) if self.withheld is not None else None

    # --- devices ---------------------------------------------------------------------------

    @api(read_only=True, needs="read")
    def devices(self) -> list[dict]:
        """This identity's devices (from its authority)."""
        return [{**d, "wid": b32(d["wid"]), "device": b32(d["device"]) if d["device"] else None}
                for d in self.repo.devices()]

    @api(needs="devices")
    def set_device_box(self, wid: str, on: bool):
        """(Admin.) Trust a device with messages and circles, or stop (C.K.2):
        published with the next flush. A device trusted again gets the keys
        from one that holds them; one no longer trusted gets new ones kept
        from it."""
        self._require_admin("change what devices may read")
        self.repo.set_device_box(unb32(wid), bool(on))

    @api(needs="devices")
    def revoke_device(self, wid: str):
        """(Admin.) Revoke a lost or retired device: its writer (after what it
        published: needs the network), publisher and admin keys, in one
        authority revision published with the next flush."""
        self._require_admin("revoke devices")
        repo = self.repo
        # first everything it published, so its writer ends after that (not at what we held)
        repo.pull(self._home_fetcher(repo))
        repo.revoke_device(unb32(wid))

    @api(read_only=True, needs="read")
    def box_backup(self) -> dict:
        """Whether a box backup key is set up (C.B.2)."""
        return {"set": self.repo.box_backup() is not None}

    @api(needs="secret")
    def set_box_backup(self) -> dict:
        """A new box backup key (any old one is retired): {"key"}, shown once.
        With it, a device that took over after every device was lost can
        read the box again (follows, drafts, backed-up messages)."""
        return {"key": self.repo.set_box_backup().hex()}

    @api(needs="secret")
    def restore_box(self, key: str) -> dict:
        """Open the box again with the backup key, then merge the message
        history backed up in it: {"keys", "messages"}."""
        n = self.repo.restore_box(parse_recovery_key(key, "a box backup key"))
        return {"keys": n, "messages": self.repo.dm.restore()}

    # --- archives (coulomb_app.archive): moving to a version that can't read this one ------------

    movers = None  # (a server's: who moved here already, `known()`, `add(moved)`, `locate(iid)`)

    @api(read_only=True, needs="secret")
    def export_archive(self, passphrase: str) -> str:
        """Everything this account made (posts, follows, circles, messages...),
        sealed with `passphrase`, base64: for a later version to import."""
        from . import archive

        return base64.b64encode(archive.seal(archive.export(self), passphrase)).decode()

    @api(needs="secret")
    def import_archive(self, data: str, passphrase: str) -> dict:
        """Make an archive's content again as this account: {"posts",
        "follows", ..., "pending": what waits for others to move, "skipped"}."""
        from . import archive

        try:
            raw = base64.b64decode(data, validate=True)
        except ValueError:
            raise archive.ArchiveError("not a coulomb archive") from None
        content = archive.unseal(raw, passphrase)
        if "account" in content:
            raise archive.ArchiveError("this archive holds an account to open with its old password "
                                       "(a server's Settings → Archive)")
        return self.import_content(content)

    def import_content(self, content: dict) -> dict:
        """(import_archive's, once the archive is open.)"""
        from . import archive

        m = self.movers
        got = archive.import_(self, content, m.known() if m else None, m.locate if m else None)
        if m is not None:
            m.add(got["moved"])
        return {k: v for k, v in got.items() if k != "moved"}

    @api(needs="post")
    def relink_archive(self) -> int:
        """What an import left waiting on others, linked to where they moved since."""
        from . import archive

        m = self.movers
        return archive.relink(self, m.known(), m.locate) if m is not None else 0

    @api(read_only=True, needs="settings")
    def recovery_warnings(self) -> list[str]:
        """Recovery factor locations that no longer serve the identity, as this device last
        checked them while publishing (C.P.3): each a sentence for the owner."""
        return self.repo.factor_problems()

    @api(read_only=True, needs="secret")
    def check_recovery_key(self, recovery_key: str) -> bool:
        """Whether it's one of the identity's current recovery keys (the policy it opens,
        never anything signed or written: nothing about the identity changes). An old one,
        already used, isn't told apart from a wrong one, nor which of several it is."""
        try:
            self.repo.recovery_signer(parse_recovery_key(recovery_key))
        except (ValueError, RepoError):
            return False
        return True

    @api(needs="secret")
    def replace_controller(self, recovery_key: str):
        """With the recovery key: a new controller generation in which this
        device is the controller and the only admin and publisher, every
        other device's writer ended at what it published. For when the device
        holding the controller key (the one the identity was created on) is
        lost or stolen."""
        repo = self.repo
        new = repo.take_over([repo.recovery_signer(parse_recovery_key(recovery_key))],
                             repo.keys.get("label") or "device")
        return {"recovery": [k.seed.hex() for k in new]}

    @api(needs="secret")
    def set_signing(self, preset: str, recovery_key: str):
        """With the recovery key: move the identity to another kind of
        signature ("classic", "standard", "all": coulomb.suites.SIGN_PRESETS).
        This device gets new keys of that kind; other devices keep theirs
        until they're added again. Returns the new recovery keys (the one
        used is spent)."""
        from coulomb import suites

        suites.sign_spec(preset)
        repo = self.repo
        new = repo.set_signing(preset, [repo.recovery_signer(parse_recovery_key(recovery_key))])
        return {"recovery": [k.seed.hex() for k in new], "signing": repo.signing}

    @api(read_only=True, needs="read")
    def trusted_recoveries(self) -> list[str]:
        """The self-recoveries (C.P.7; digests, hex) I've chosen to trust: their people aren't
        marked unchecked for me."""
        got = self.repo.store.state("trusted-recoveries")
        return list(got) if isinstance(got, list) else []

    @api(needs="secret")
    def reshape_recovery(self, recovery_key: str, shares: int) -> dict:
        """With a recovery key: a recovery (a new controller; everything else stays) whose next
        policy is any one of `shares` new keys. Returns {"recovery": them (hex)}."""
        if shares not in (1, 2):
            raise ValueError("one or two recovery keys")
        repo = self.repo
        new = repo.recover([repo.recovery_signer(parse_recovery_key(recovery_key))], shares=shares)
        return {"recovery": [k.seed.hex() for k in new]}

    @api(needs="follow")
    def trust_recovery(self, digest: str, on: bool = True):
        """Trust (or no longer) someone's recovery made by their own device (C.P.7)."""
        bytes.fromhex(digest)
        got = [d for d in self.trusted_recoveries() if d != digest] + ([digest] if on else [])
        self.repo.store.set_state("trusted-recoveries", got[-1000:])

    @api(needs="secret")
    def self_recover(self, shares: int = 1) -> dict:
        """The recovery key is lost: this device, holding the controller, makes a new one by
        itself (C.P.7). Others see the identity marked as recovered without its recovery key
        until they trust it (or, for those who don't follow it, a while); the old key, if it's
        ever found and used, undoes this. Returns {"recovery": the new keys (hex)}."""
        new = self.repo.self_recover(shares)
        return {"recovery": [k.seed.hex() for k in new]}

    @api(needs="follow")
    def follow(self, identity: str, location: str):
        """Follow; with witnesses configured (`set_witnesses`), first check
        that enough of them saw the same identity at that location (C.B.9)."""
        iid, loc = parse_identity(identity.strip()), location.strip()
        w = self.settings.get("witnesses") or {}
        if w.get("list"):
            from coulomb.services import witnessed
            from coulomb.sync import fetch_identity

            loc = loc if loc.endswith("/") else loc + "/"
            auth, _ = fetch_identity(self.repo.store, iid, [loc], self.client.fetcher)
            witnessed(self.repo.dm._net(), [{"url": x["url"], "key": unb32(x["key"])} for x in w["list"]],
                      auth, loc, int(w.get("k") or 1))
        self.app.follow(iid, loc)

    @api(needs="settings")
    def set_witnesses(self, witnesses: list[dict], k: int = 1) -> dict:
        """Your own witnesses ([{"url", "key"}]), and how many must agree on
        a new account before you follow it. [] turns the check off."""
        clean = [{"url": x["url"].strip(), "key": x["key"].strip()} for x in witnesses]
        for x in clean:
            unb32(x["key"])
        if clean and not 1 <= int(k) <= len(clean):
            raise ValueError("k must be between 1 and the number of witnesses")
        self._save(witnesses={"list": clean, "k": int(k)})
        return self.settings["witnesses"]

    @api(read_only=True, needs="read")
    def services(self) -> dict:
        """The identity's live services (C.B.9), this reader's witnesses, and
        this device's push service (C.L: never needed; it wakes the device
        instead of it polling)."""
        p = self.repo.dm.push_info()
        return {"services": [{"kind": s["kind"], "url": s["url"], "key": b32(s["key"])}
                             for s in self.repo.authority.services],
                "witnesses": self.settings.get("witnesses") or {"list": [], "k": 1},
                "push": {"url": p["url"], "key": b32(p["key"]),
                         "channel": (self.repo.dm.st["push"].get("channel") or {}).get("kind", "mailbox")}
                if p else None,
                "admin": self.repo.is_admin}

    @api(needs="settings")
    def set_push(self, url: str | None = None, key: str | None = None) -> dict:
        """This device's push service (anyone's: it learns only when this
        device is woken), or none: then the app polls."""
        if url and key:
            self.repo.dm.set_push({"url": url.strip(), "key": unb32(key.strip())})
            self.repo.dm.wake_ref()  # register now, so a wrong address shows at once
        else:
            self.repo.dm.set_push(None)
        return self.services()

    @api(needs="settings")
    def set_push_channel(self, channel: dict | None) -> dict:
        """Be woken through the phone's or browser's platform (the token or
        subscription it handed the app: {"kind": "apns"|"fcm", "token"} or
        {"kind": "webpush", "endpoint"}), or None: the mailbox again."""
        self.repo.dm.set_channel(channel)
        self.repo.dm.watch()
        return self.services()

    @api(needs="secret")
    def push_info(self) -> dict | None:
        """{"url", "key" (bytes), "mailbox"} for the app's waiter, or None."""
        return self.repo.dm.push_info()

    @api(needs="settings")
    def set_services(self, services: list[dict]):
        """(Admin.) Replace the identity's service list: [{"kind": "inbox" or
        "prekeys", "url", "key" (the service's key, as it printed it)}]."""
        self.repo.set_services([{"kind": s["kind"], "url": s["url"].strip(), "key": unb32(s["key"].strip())}
                                for s in services])
        return self.services()

    @api(needs="settings")
    def set_delivery(self, identity: IdentityId, mode: str):
        """Per conversation: "live" (their inbox if they have one, else
        published), "required" (their inbox or nothing), "static"."""
        self.repo.dm.set_delivery(identity, mode)

    @api(read_only=True, needs="read-private")
    def following(self) -> list[dict]:
        """Accounts this identity follows: [{"identity", "name", "bio", "avatar" (an object
        id, or None), "location", "public" (a public follow record, not just the box), "muted"}]."""
        app = self.app
        public, muted = app.following(public=True), app.muted()
        out = []
        for iid, locs in app.following().items():
            p = app.host.profiles.get(iid)
            out.append({"identity": identity_text(iid), "name": app.shown_name(iid), "bio": p["bio"],
                        "avatar": object_text(p["picture"]) if p["picture"] else None,
                        "location": (locs or [""])[0], "public": iid in public, "muted": iid in muted})
        return sorted(out, key=lambda f: (f["name"].lower(), f["identity"]))

    @api(read_only=True, needs="read-private")
    def followed(self, identity: IdentityId) -> dict | None:
        """Whether this identity follows `identity`: {"identity", "name", "bio", "avatar",
        "location", "locations", "public", "muted"} (as `following`'s entries, with every
        location), or None. Reads that one account's follow, not the whole list."""
        app = self.app
        got = app.follow_of(identity)
        if got is None:
            return None
        locs, public = got
        p = app.host.profiles.get(identity)
        return {"identity": identity_text(identity), "name": app.shown_name(identity), "bio": p["bio"],
                "avatar": object_text(p["picture"]) if p["picture"] else None, "location": (locs or [""])[0],
                "locations": list(locs), "public": public, "muted": identity in app.muted()}

    @api(needs="follow")
    def unfollow(self, identity: IdentityId):
        self.app.unfollow(identity)

    @api(read_only=True, needs="read")
    def preferences(self) -> dict:
        """Identity-wide settings: {"public_follows", "message_backup",
        "rooms_in_list"} (in the personal box) and "aggregate" (in the
        authority: None, "index" or "serve", C.A.1). (Not `settings`: that's
        this device's profile.json.)"""
        return {**self.app.settings(), "public_follows": self.app.host.follows.public(), **self.chat.settings(),
                "aggregate": self.repo.authority.aggregate}

    @api(needs="settings")
    def set_aggregate(self, level: str | None):
        """(Admin.) Consent to aggregation services: None, "index" (they may
        point to your posts) or "serve" (also serve copies of them)."""
        self.repo.set_aggregate(level or None)
        return self.preferences()

    @api(needs="settings")
    def set_public_follows(self, on: bool):
        """"Publish who I follow" (off: follows are sealed in the box)."""
        self.app.set_public_follows(bool(on))
        return self.preferences()

    @api(read_only=True, needs="read-private")
    def messages_missing(self) -> bool:
        """This device was restored without its messages (`Repo.private_missing`)."""
        return self.repo.private_missing

    @api(needs="message")
    def restart_messages(self) -> dict:
        """Start this device's messages again (`Repo.restart_private`):
        {"elsewhere": whether another device will send the box's keys}."""
        return {"elsewhere": self.repo.restart_private(self.client.private_vault_anew())}

    @api(needs="devices")
    def start_new_box(self):
        """(No device or backup key holds the box's keys.) A new box: what
        the old keys sealed stays unreadable."""
        self._require_admin("start a new box")
        self.repo.start_new_box()

    @api(read_only=True, needs="read")
    def storage(self) -> dict:
        """What this device keeps (`coulomb.keep`): {"kinds": [{"name",
        "label", "private", "sizes"}] (the core's and the parts'), "policy":
        {kind: {"days", "mb"}}, "bytes": {kind: bytes, or None}}."""
        from coulomb import keep
        from coulomb.repo import Locked

        try:
            items = self.repo.items
        except Locked:
            items = None
        st = self.repo.store
        return {"kinds": [{"name": k.name, "label": k.label, "private": k.private, "sizes": k.sizes}
                          for k in keep.kinds(st)],
                "policy": keep.policy(st), "bytes": keep.usage(st, items)}

    @api(needs="settings")
    def set_storage(self, kind: str, days: int | None, mb: int | None) -> dict:
        """Limit what this device keeps of one kind (`storage()["kinds"]`); applied at once."""
        from coulomb import keep
        from coulomb.repo import Locked

        keep.set_policy(self.repo.store, **{kind: {"days": days, "mb": mb}})
        keep.keep_public(self.repo.store, self.repo.clock())
        try:
            keep.keep_private(self.repo.store, self.repo.items, self.repo.clock())
        except Locked:
            pass  # (at the next sync once it's unlocked)
        return self.storage()

    # --- every chat in one list -------------------------------------------------------------

    # --- public rooms (chat.rooms) -----------------------------------------------------------

    @api(read_only=True, needs="read-private")
    def delivery(self, identity: IdentityId) -> dict:
        iid = identity
        auth = self.repo.dm.authority(iid)
        return {"mode": self.repo.dm.delivery(iid), "inbox": bool(auth and auth.service("inbox"))}

    def _own_due(self, what: str, now: float) -> bool:
        """Whether looking for the identity's other devices' writing (`what`) is due: every
        OWN_EVERY_S, and after a failure twice as long each time (OWN_BACKOFF_MOST_S at most)."""
        at, _wait = self.__dict__.setdefault("_own", {}).get(what, (0.0, 0.0))
        return now >= at

    def _own_done(self, what: str, now: float, error: Exception | None = None) -> None:
        own = self.__dict__.setdefault("_own", {})
        if error is None:
            own[what] = (now + OWN_EVERY_S, 0.0)
            self.__dict__.setdefault("own_errors", {}).pop(what, None)
            return
        wait = min(OWN_BACKOFF_MOST_S, max(OWN_EVERY_S, own.get(what, (0.0, 0.0))[1] * 2))
        own[what] = (now + wait, wait)
        self.__dict__.setdefault("own_errors", {})[what] = str(error) or type(error).__name__
        log.warning("%s: %s (again in %d s)", what, self.own_errors[what], wait)

    def _pull_limited(self) -> bool:
        """(A publishing device.) What the identity's limited devices wrote
        (they don't build the site): pulled, so the next flush publishes it.
        True if anything arrived."""
        if self.state() != "ready" or not self.repo.is_publisher():
            return False
        repo, own = self.repo, self.repo.keys.get("wid")
        ws = [w for w, g in repo.authority.writers.items()
              if w != own and g.get("end") is None and ("scope" in g or g.get("inbox"))]
        now = time.time()
        if not ws or not self._own_due("limited devices", now):  # (through the home: API calls, on GitHub)
            return False
        try:
            got = repo.pull(self._home_fetcher(repo), writers=ws)
        except Exception as e:  # noqa: BLE001 -- unreachable: later
            self._own_done("limited devices", now, e)
            return False
        self._own_done("limited devices", now)
        return any((r or {}).get("new") for r in got.values())

    def _pull_devices(self) -> bool:
        """What the identity's other devices published since (else seen only at this one's next
        publish). From the site as anyone reads it, not the home's API (a GitHub token's hourly
        calls are shared by every device), and only when its `mine` head changed: the writers
        it lists ahead of what's here. Every OWN_EVERY_S at most. True if anything arrived."""
        if self.state() != "ready":
            return False
        now = time.time()
        if not self._own_due("other devices", now):
            return False
        repo, own, st = self.repo, self.repo.keys.get("wid"), self.repo.store
        base = st.get_meta("own_base") or repo.authority.locations[0]
        was = repo.fetcher  # (what reads on demand goes on as it was: pull keeps its fetcher)
        try:
            raw = self.client.fetcher.get(base + layout.view_head("mine"), mutable=True)
            if raw is None or raw == self.__dict__.get("_own_head"):
                self._own_done("other devices", now)
                return False
            cp = decode(raw, CHECKPOINT_MAX)  # (only which writers to ask for: what's pulled is checked)
            limited = repo.is_publisher()  # (a publisher has the limited ones from the home: _pull_limited)
            ws = [w for w, s, _d in cp.get("frontier") or [] if isinstance(w, bytes) and w != own
                  and isinstance(s, int) and s > st.head_seq(repo.iid, w)
                  and not (limited and ("scope" in (g := repo.authority.writers.get(w) or {}) or g.get("inbox")))]
            got = repo.pull(self.client.fetcher, writers=ws) if ws else {}
        except Exception as e:  # noqa: BLE001 -- unreachable, or a head that isn't one: later
            self._own_done("other devices", now, e)
            return False
        finally:
            repo.fetcher = was or repo.fetcher
        self._own_head = raw
        self._own_done("other devices", now)
        return any((r or {}).get("new") for r in got.values())

    @api(needs="sync")
    def sync(self) -> int:
        """Fetch followed accounts; returns how many new entries arrived."""
        reps = self.app.sync()
        if self.settings.get("joining"):
            try:
                self._finish_join()
            except Exception:  # noqa: BLE001, S110 -- tried again at the next sync
                pass
        changed = any(getattr(r, k, None) for r in reps.values() for k in ("added", "updated", "deleted"))
        changed = self._pull_limited() or changed
        changed = self._pull_devices() or changed
        if changed and self.state() == "ready" and self.repo.is_publisher():  # (limited devices build no pages)
            # what arrived can change my pages (replies to my posts, reactions): render them, so the next
            # flush publishes them -- else they'd wait for my next change of my own
            self.app.host.render()  # (every part's pages: the microblog's, the gallery's)
        return sum(len(getattr(r, "added", ()) or ()) for r in reps.values())








class _SiteFirst:
    """The home's fetcher, but a file that never changes (a commit, an object, a node: under its
    hash) is asked of the site as anyone reads it first, and of the home (on GitHub: API calls,
    which a token's devices share) only when the site hasn't got it yet (just published)."""

    def __init__(self, home, site, locations: list[str]):
        self.home, self.site = home, site
        self.locations = [u if u.endswith("/") else u + "/" for u in locations]
        self.log = getattr(home, "log", [])

    def here(self, url: str) -> bool:
        here = getattr(self.home, "here", None)
        return here is not None and here(url)

    def get(self, url: str, mutable: bool = False) -> bytes | None:
        base = next((b for b in self.locations if url.startswith(b)), None)
        if base is not None and not mutable and not layout.is_mutable(url[len(base):]):
            try:
                got = self.site.get(url)
            except Exception:  # noqa: BLE001 -- not there (or out of reach): the home's copy
                got = None
            if got is not None:
                return got
        return self.home.get(url, mutable)


def parse_recovery_key(text: str, what: str = "a recovery key") -> bytes:
    t = "".join(text.split()).lower()
    try:
        seed = bytes.fromhex(t)
    except ValueError:
        seed = b""
    if len(seed) != 32:
        raise ValueError(f"{what} is 64 hexadecimal characters")
    return seed


# what a limited device may write (C.L.9: a scoped writer grant, enforced by every reader); never
# follows, the profile, settings or devices, and never deleting
MAY = {
    "posts": ["coulomb.microblog.*"],
    "messages": ["coulomb.sealed@1", "coulomb.devkeys@1", "coulomb.dm-*", "coulomb.mls-*"],
}


def serving(destinations: list[dict], location: str) -> list[dict]:
    """The first destination (the home) serves the site address given at setup."""
    return [{**d, "location": d.get("location") or location} if i == 0 else d for i, d in enumerate(destinations)]




def parse_iid(identity: str) -> bytes:
    return parse_identity(identity.strip())


__all__ = ["Profile", "classify", "normalize_location", "parse_iid"]






