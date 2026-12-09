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
import contextlib
import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

from chat import Chat, attach
from coulomb import pairing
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
from coulomb.repo import SAME, DeviceRevoked, PublishConflict, Repo
from coulomb.sync import SyncError, served_by
from coulomb.transport import (
    FetchError,
    FolderTarget,
    HttpError,
    TargetConflict,
    round_fetcher,
)
from coulomb.vault import VaultError, write_atomic
from microblog.app import App

from . import destinations as dst
from .api import CircleId, Conversation, HexBytes, IdentityId, ObjectId, api
from .models import Post


def _subject(text: str) -> bytes:
    t = text.strip()
    return parse_identity(t) if t.startswith("c1i") else parse_object(t)


def _subject_text(subject: bytes) -> str:
    from coulomb.ids import is_oid

    return object_text(subject) if is_oid(subject) else identity_text(subject)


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


class Profile:
    def __init__(self, client, pid: str):
        self.client, self.pid = client, pid
        self.base = client.base / "profiles" / pid
        self.dir = self.base / "device"
        self._app: App | None = None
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
        try:
            repo = Repo.open(self.dir, vault=vault, private_vault=private)
        except VaultError:
            if private is None or private is SAME:
                raise
            repo = Repo.open(self.dir, vault=vault, private_vault=None)  # (sealed elsewhere: `private_missing`)
        self._keep_out_of_backups(repo)
        return repo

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

    @api
    def aggregator(self) -> dict | None:
        """The aggregator this device reads through: {"url", "heads", "query",
        "cache", "own"} (own: chosen here, not the default), or None."""
        own = self.settings.get("aggregator", "default")
        a = self.client.aggregator if own == "default" else own
        return {**a, "own": own != "default"} if a else None

    @api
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
            self._app.repo.store.close()
            self._app = None

    def summary(self) -> dict:
        s = self.settings
        return {"id": self.pid, "name": s.get("name", ""), "identity": s.get("identity", ""),
                "state": self.state()}

    @api(read_only=True)
    def whoami(self) -> dict:
        r = self.repo
        return {"id": self.pid, "name": self.settings.get("name", ""), "identity": identity_text(r.iid),
                "location": r.authority.locations[0], "locations": list(r.authority.locations),
                "device": b32(r.device_key), "admin": r.is_admin,
                "publisher": r.is_publisher()}

    # --- setting up --------------------------------------------------------------------------

    def create(self, name: str, location: str, destinations: list[dict], bio: str | None = None) -> list[str]:
        repo, rec = Repo.new(self.dir, [location], label="first device", **self._tiers())
        self._app = self._new_app(repo)
        self._app.set_profile(name, bio)
        self._save(name=name, identity=identity_text(repo.iid), ready=True, destinations=[])
        for d in serving(destinations, location):
            self.add_destination(d)
        return [k.seed.hex() for k in rec]

    def create_hosted(self, name: str, inv: dict, site: str, bio: str | None = None) -> list[str]:
        """A new identity whose site is on a content host, from an invite
        (`coulomb.host.parse_invite`): claim the site, and use the server's
        other roles (inbox, prekeys, sequencer: listed in the identity; push:
        this device's)."""
        sites = inv.get("sites") or inv["url"].rsplit("host/", 1)[0] + "s/"
        rec = self.create(name, f"{sites}{site}/", [
            {"kind": "host", "url": inv["url"], "key": b32(inv["key"]), "name": site, "invite": b32(inv["code"]),
             "home": True, "sites": sites}], bio)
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
        return round_fetcher(self.target(home), repo.keys.get("locations") or repo.authority.locations,
                             self.client.fetcher)

    @api
    def check_grant(self) -> bool:
        """Joined devices: once granted (and published by the admin), start
        from the latest checkpoint. True when ready."""
        repo = self._open()
        f = self._home_fetcher(repo)
        repo.refresh_identity(f)
        if not (repo.keys.get("wid") and repo.is_publisher()):
            repo.store.close()
            return False
        app = self._new_app(repo)
        repo.bootstrap(f, selections=app.own_selections())
        self._app = app
        if self.client.service_net is not None:
            repo.dm.net = self.client.service_net
        self._save(ready=True, name=self._app.name(repo.iid))
        try:
            self._finish_join()
        except Exception:  # noqa: BLE001, S110 -- the certificate can come later (sync looks again)
            pass
        return True

    @api
    def grant(self, request: str, admin: bool = False, history: bool = False, box: bool = True) -> str | None:
        """(Admin device.) Grant a joining device; it is published with the
        next flush. With admin=True also returns an admin cert for it.
        history: seal this device's message history to it (C.B.7). box: trust
        it with messages and circles (C.K.2)."""
        req = decode(unb32(request.strip()))
        self.repo.grant_device(req, history=history and box, box=box)
        return b32(encode(self.repo.issue_admin(req))) if admin else None

    @api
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

    @api
    def add_device_code(self, admin: bool = False, history: bool = False, box: bool = True) -> dict:
        """(Admin device.) A one-time code for a new device: it holds the
        identity, the site address, the home destination with its
        credentials, and a pairing key. Returns {"code", "id", "inbox"
        (whether the new device's request comes back by itself)}."""
        if not self.repo.is_admin:
            raise ValueError("only an admin device can add devices")
        home = self._home()
        if home is None:
            raise dst.DestinationError("publish your site somewhere first (Publish): a new device needs a home")
        secret = {k: v for k, v in (self.secrets().get(home["id"]) or {}).items() if k != "invite"}
        cfg = {k: v for k, v in home.items() if k != "id"}
        key = os.urandom(32)
        pid = b32(pairing.kid(key))
        self._set_pairings({**self._pairings(), pid: {"key": b32(key), "admin": bool(admin), "box": bool(box),
                                                      "history": bool(history), "at": int(time.time() * 1000)}})
        inbox = self.repo.authority.service("inbox")
        if inbox is not None:  # (enrolled now, if it wasn't: the new device's request goes there)
            try:
                self.repo.dm._own(inbox, "fetch")
            except Exception:  # noqa: BLE001 -- unreachable or not published yet: pasting works anyway
                inbox = None
        return {"code": pairing.make_code(self.repo.iid, home.get("location") or self.repo.authority.locations[0],
                                          [{**cfg, **secret}], key),
                "id": pid, "inbox": inbox is not None}

    @api
    def cancel_device_code(self, pair_id: str):
        self._set_pairings({i: p for i, p in self._pairings().items() if i != pair_id})

    @api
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
        return out

    @api
    def inspect_request(self, request: str) -> dict:
        """{"label", "words"} of a device request (pasted, or from the inbox)."""
        raw = unb32(request.strip())
        req = decode(raw)
        if not (isinstance(req, dict) and isinstance(req.get("key"), bytes)):
            raise ValueError("that isn't a device request")  # noqa: TRY004 -- a user's input
        return {"label": str(req.get("label") or "device"), "words": pairing.check_words(raw),
                "emoji": pairing.check_emoji(raw)}

    @api
    def approve_device(self, pair_id: str, request: str) -> dict:
        """(Admin device.) Grant the device whose request came back for code
        `pair_id`, with what the code was made for (admin, history). An
        admin certificate goes back through the inbox. Returns {"label",
        "cert"}: the certificate only if it couldn't be sent (then paste it)."""
        p = self._pairings().get(pair_id)
        if p is None:
            raise ValueError("that code expired or was cancelled: make a new one")
        info = self.inspect_request(request)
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
        self.cancel_device_code(pair_id)
        dm = self.repo.dm
        dm.st["pair_inbox"] = [d for d in dm.st.get("pair_inbox", []) if pairing.open_item([key], d) is None]
        dm.save()
        return {"label": info["label"], "cert": None if sent or not cert else cert}

    def send_join_request(self, key: bytes, request: str) -> dict:
        """(New device.) Send our device request back sealed with the code's
        pairing key, through the identity's inbox. Returns {"sent", "words"}."""
        from coulomb.services import HttpNet, call

        raw = unb32(request)
        self._save(joining={"key": b32(key), "at": int(time.time() * 1000)})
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
        return {"sent": sent, "words": pairing.check_words(raw), "emoji": pairing.check_emoji(raw)}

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
        if j is None or int(time.time() * 1000) - j["at"] > pairing.PAIRING_TTL_MS:
            self._save(joining=None)

    # --- destinations ------------------------------------------------------------------------

    @api(read_only=True)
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

    @api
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

    @api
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

    @api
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

    @api(read_only=True)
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

    @api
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

    @api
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

    @api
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
        name = dst.build(d).name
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
        return n

    @api(read_only=True)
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
        home_ok = True
        if self._pending(home) != 0:
            home_ok = self._attempt(home, offline, lambda: self._round(home))
            if home_ok:  # what we wrote is out: wake the people it's for
                try:
                    self.repo.dm.wake_pending()
                except Exception:  # noqa: BLE001, S110 -- a wake-up is only a hint; they'll poll
                    pass
        if home_ok and self._pending(home) == 0:
            self.chat.rooms.announce()  # (what I said in rooms is on my site now: point the rooms at it)
            try:
                self.app.syndicate()  # (open-web pings and webmentions, when turned on)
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
        self.repo.sync_publish(f, target, render=lambda _r: app.render(), backoff=0 if WEB else 0.05)

    # --- everyday ----------------------------------------------------------------------------

    @api
    def post(self, text: str, reply_to: ObjectId | None = None, quote: ObjectId | None = None,
             images: list[dict] = (), circle: str | None = None) -> str:
        """Commit a post on this device (instant, offline-safe); `flush`
        publishes it. images: [{"data": base64, "alt"}] -- checked and
        stripped of metadata, stored in this identity's repo (published to
        its own destinations like everything else)."""
        imgs = [(_unb64(i.get("data")), "", i.get("alt") or "") for i in images]
        return object_text(self.app.post(text, reply_to,
                                         quote, imgs,
                                         circle=_cid(circle) if circle else None))

    # --- circles (C.C) -------------------------------------------------------------------

    @api(read_only=True)
    def circles(self, kind: str | None = "posts") -> list[dict]:
        """[{"id", "name", "kind", "status", "members", "admin", "locked"}]."""
        return [{**{k: v for k, v in c.items() if k != "cid"}, "id": c["cid"].hex()}
                for c in self.repo.circles.list() if kind is None or c["kind"] == kind]

    @api(read_only=True)
    def spaces(self) -> list[dict]:
        """The circles shown as spaces (circles of posts I'm in), each with
        its own chat: [{"id", "name", "unread" (in its chat)}]."""
        cc = self.chat.circle_chats
        return [{"id": c["id"], "name": c["name"], "unread": cc.unread("circle-" + c["id"])}
                for c in self.circles() if c["status"] == "in"]

    @api(read_only=True)
    def circle_of(self, eid: str) -> str | None:
        """The circle a post is sealed to (None: public)."""
        try:
            cid = self.app.circle_posts.of(parse_object(eid))
        except ValueError:
            return None
        return cid.hex() if cid else None

    @api(read_only=True)
    def circle(self, cid: str) -> dict:
        """{"id", "name", "kind", "status", "rotate", "me_admin", "members": [{"identity", "name", "admin", "me"}]}."""
        r = self.repo.circles.roster(_cid(cid))
        admins, app = set(r["admins"]), self.app
        members = [{"identity": identity_text(i), "name": app.name(i) or "", "admin": i in admins, "me": i == app.me}
                   for i in r["members"]]
        members.sort(key=lambda m: (not m["admin"], m["name"].lower(), m["identity"]))
        return {"id": cid, "name": r["name"], "kind": r["kind"], "status": r["status"], "rotate": r["rotate"],
                "me_admin": r["me_admin"], "members": members}

    @api
    def circle_create(self, name: str, kind: str = "posts") -> str:
        if not name.strip():
            raise ValueError("give it a name")
        return self.repo.circles.create(name.strip(), kind).hex()

    @api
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

    @api(read_only=True)
    def circle_invites(self) -> list[dict]:
        """[{"id", "name", "identity", "by"}]: circles I was added to and can't see yet."""
        have = {c["id"] for c in self.circles(None)}
        return [{"id": cid, "name": v["name"], "identity": identity_text(v["from"]),
                 "by": self.app.name(v["from"]) or ""}
                for cid, v in self.repo.dm.st.get("circle_invites", {}).items() if cid not in have]

    @api
    def circle_join(self, cid: str):
        """Accept: follow who added me (privately) and take the circle's welcome."""
        v = self.repo.dm.st.get("circle_invites", {}).get(cid)
        if v is None:
            raise ValueError("no such invite")
        self.app.follow(v["from"], v["loc"], public=False)
        self.sync()

    @api
    def circle_remove(self, cid: CircleId, identity: IdentityId):
        self.repo.circles.remove(cid, [identity])

    @api
    def circle_admin(self, cid: CircleId, identity: IdentityId, on: bool):
        self.repo.circles.set_admin(cid, identity, on)

    @api
    def circle_rotation(self, cid: CircleId, ms: int):
        self.repo.circles.set_rotation(cid, int(ms))

    @api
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

    @api(read_only=True)
    def view(self, route: list) -> dict:
        v = self.app.view(list(route))
        return _unhidden(v, self.hidden) if self.hidden is not None else v

    @api(read_only=True)
    def unseen(self) -> int:
        """Notifications that arrived since they were last looked at."""
        return self.app.unseen()

    @api(read_only=True)
    def blob(self, oid: ObjectId, fetch: bool = False) -> str | None:
        """An image this device holds, base64 (ours, or a followed account's).
        `fetch`: if it isn't held, from its owner's site."""
        from coulomb.media import IMAGE_MAX

        data = self.app.blob(oid, fetch)
        if data is None or len(data) > IMAGE_MAX:  # someone else's oversized blob isn't shown
            return None
        return base64.b64encode(data).decode()

    @api
    def like(self, eid: ObjectId, on: bool = True):
        (self.app.like if on else self.app.unlike)(eid)

    @api
    def repost(self, eid: ObjectId, on: bool = True):
        (self.app.repost if on else self.app.unrepost)(eid)

    @api
    def delete(self, eid: ObjectId):
        self.app.delete(eid)

    @api
    def edit_post(self, eid: ObjectId, text: str):
        self.app.edit_post(eid, text)

    @api
    def react(self, eid: ObjectId, key: str, on: bool = True):
        """React to a post with an emoji (public, like a like)."""
        self.app.react(eid, key, bool(on))

    @api(read_only=True)
    def about(self) -> dict:
        """This identity's profile (name, bio, avatar)."""
        return self.app._profile_view()

    @api
    def set_profile(self, name: str | None = None, bio: str | None = None, avatar: str | None = None,
                    remove_avatar: bool = False) -> dict:
        """avatar: base64 image data (checked and stripped like any upload)."""
        self.app.set_profile(name.strip() if name is not None else None, bio,
                             _unb64(avatar) if avatar else None, remove_avatar=remove_avatar)
        if name is not None:
            self._save(name=name.strip())
        return self.about()

    # --- devices ---------------------------------------------------------------------------

    @api(read_only=True)
    def devices(self) -> list[dict]:
        """This identity's devices (from its authority)."""
        return [{**d, "wid": b32(d["wid"]), "device": b32(d["device"]) if d["device"] else None}
                for d in self.repo.devices()]

    @api
    def set_device_box(self, wid: str, on: bool):
        """(Admin.) Trust a device with messages and circles, or stop (C.K.2):
        published with the next flush. A device trusted again gets the keys
        from one that holds them; one no longer trusted gets new ones kept
        from it."""
        self._require_admin("change what devices may read")
        self.repo.set_device_box(unb32(wid), bool(on))

    @api
    def revoke_device(self, wid: str):
        """(Admin.) Revoke a lost or retired device: its writer (after what it
        published: needs the network), publisher and admin keys, in one
        authority revision published with the next flush."""
        self._require_admin("revoke devices")
        repo = self.repo
        # first everything it published, so its writer ends after that (not at what we held)
        repo.pull(self._home_fetcher(repo))
        repo.revoke_device(unb32(wid))

    @api(read_only=True)
    def box_backup(self) -> dict:
        """Whether a box backup key is set up (C.B.2)."""
        return {"set": self.repo.box_backup() is not None}

    @api
    def set_box_backup(self) -> dict:
        """A new box backup key (any old one is retired): {"key"}, shown once.
        With it, a device that took over after every device was lost can
        read the box again (follows, drafts, backed-up messages)."""
        return {"key": self.repo.set_box_backup().hex()}

    @api
    def restore_box(self, key: str) -> dict:
        """Open the box again with the backup key, then merge the message
        history backed up in it: {"keys", "messages"}."""
        n = self.repo.restore_box(parse_recovery_key(key, "a box backup key"))
        return {"keys": n, "messages": self.repo.dm.restore()}

    @api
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

    @api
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

    @api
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

    @api(read_only=True)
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

    @api
    def set_push(self, url: str | None = None, key: str | None = None) -> dict:
        """This device's push service (anyone's: it learns only when this
        device is woken), or none: then the app polls."""
        if url and key:
            self.repo.dm.set_push({"url": url.strip(), "key": unb32(key.strip())})
            self.repo.dm.wake_ref()  # register now, so a wrong address shows at once
        else:
            self.repo.dm.set_push(None)
        return self.services()

    @api
    def set_push_channel(self, channel: dict | None) -> dict:
        """Be woken through the phone's or browser's platform (the token or
        subscription it handed the app: {"kind": "apns"|"fcm", "token"} or
        {"kind": "webpush", "endpoint"}), or None: the mailbox again."""
        self.repo.dm.set_channel(channel)
        self.repo.dm.watch()
        return self.services()

    @api
    def push_info(self) -> dict | None:
        """{"url", "key" (bytes), "mailbox"} for the app's waiter, or None."""
        return self.repo.dm.push_info()

    @api
    def set_services(self, services: list[dict]):
        """(Admin.) Replace the identity's service list: [{"kind": "inbox" or
        "prekeys", "url", "key" (the service's key, as it printed it)}]."""
        self.repo.set_services([{"kind": s["kind"], "url": s["url"].strip(), "key": unb32(s["key"].strip())}
                                for s in services])
        return self.services()

    @api
    def set_delivery(self, identity: IdentityId, mode: str):
        """Per conversation: "live" (their inbox if they have one, else
        published), "required" (their inbox or nothing), "static"."""
        self.repo.dm.set_delivery(identity, mode)

    @api(read_only=True)
    def following(self) -> list[dict]:
        """Accounts this identity follows: [{"identity", "name", "location",
        "public" (a public follow record, not just the box), "muted"}]."""
        app = self.app
        public, muted = app.following(public=True), app.muted()
        out = [{"identity": identity_text(iid), "name": app.name(iid) or "", "location": (locs or [""])[0],
                "public": iid in public, "muted": iid in muted}
               for iid, locs in app.following().items()]
        return sorted(out, key=lambda f: (f["name"].lower(), f["identity"]))

    @api
    def unfollow(self, identity: IdentityId):
        self.app.unfollow(identity)

    @api(read_only=True)
    def preferences(self) -> dict:
        """Identity-wide settings: {"public_follows", "message_backup",
        "rooms_in_list"} (in the personal box) and "aggregate" (in the
        authority: None, "index" or "serve", C.A.1). (Not `settings`: that's
        this device's profile.json.)"""
        return {**self.app.settings(), "public_follows": self.app.host.follows.public(), **self.chat.settings(),
                "aggregate": self.repo.authority.aggregate}

    @api
    def set_aggregate(self, level: str | None):
        """(Admin.) Consent to aggregation services: None, "index" (they may
        point to your posts) or "serve" (also serve copies of them)."""
        self.repo.set_aggregate(level or None)
        return self.preferences()

    @api
    def set_syndication(self, websub: str = "", webmention: str = "", bridgy: bool = False,
                        mentions: bool = False):
        """Open-web pieces (all off by default): a WebSub hub, a webmention
        receiver, Bridgy Fed, and sending webmentions to linked pages."""
        self.app.set_syndication(websub or None, webmention or None, bool(bridgy), bool(mentions))
        return self.preferences()

    @api
    def set_public_follows(self, on: bool):
        """"Publish who I follow" (off: follows are sealed in the box)."""
        self.app.set_public_follows(bool(on))
        return self.preferences()

    @api
    def save_draft(self, text: str, reply_to: ObjectId | None = None, quote: ObjectId | None = None,
                   draft: HexBytes | None = None) -> str:
        """Keep an unpublished post in the personal box (all your devices)."""
        d = self.app.save_draft(text, reply_to,
                                quote, draft)
        return d.hex()

    @api(read_only=True)
    def drafts(self) -> list[dict]:
        return [{"id": d.hex(), "text": r.get("text", ""),
                 "reply_to": object_text(r["reply_to"]) if isinstance(r.get("reply_to"), bytes) else None,
                 "quote": object_text(r["quote"]) if isinstance(r.get("quote"), bytes) else None}
                for d, r in self.app.drafts()]

    @api
    def delete_draft(self, draft: HexBytes):
        self.app.delete_draft(draft)

    @api
    def set_message_backup(self, on: bool):
        """Keep message history in the personal box (readable by every device
        of yours, at the cost of forward secrecy for that history)."""
        self.chat.set_message_backup(bool(on))
        return self.preferences()

    @api(read_only=True)
    def conversations(self) -> list[dict]:
        """[{"identity", "name", "at", "last", "unread"}], newest first."""
        return [{"identity": identity_text(c["peer"]), "name": c["name"], "at": c["at"], "last": c["last"],
                 "unread": c["unread"], "request": c["request"]} for c in self.chat.conversations()]

    @staticmethod
    def _msg(m: dict) -> dict:
        """A message for the UI: ids as text."""
        out = {**m, "id": m["id"].hex()}
        if m.get("ref") is not None:
            out["ref"] = m["ref"].hex()
        if isinstance(m.get("from"), bytes):
            out["from"] = identity_text(m["from"])
        if m.get("reply"):
            out["reply"] = {**m["reply"], "ref": m["reply"]["ref"].hex() if m["reply"].get("ref") else None}
        return out

    @staticmethod
    def _conv(conv: str):
        """A conversation: someone's identity (text), or a group id."""
        conv = conv.strip()
        return parse_identity(conv) if conv.startswith("c1i") else conv

    @api(read_only=True)
    def conversation(self, identity: str, limit: int | None = None, before: str | None = None,
                     after: str | None = None) -> list[dict]:
        """[{"id", "ref", "at", "mine", "text", "edited", "deleted", "reactions":
        {emoji: {"n", "mine", "names"}}, "reply": {"ref", "name", "text"}} or
        {"id", "at", "notice"}], oldest first: all of it, or a page (see
        `conversation_page`)."""
        return self.conversation_page(identity, limit, before, after)["messages"]

    @api(read_only=True)
    def conversation_page(self, identity: IdentityId, limit: int | None = 50, before: str | None = None,
                          after: str | None = None) -> dict:
        """{"messages": the newest `limit` older than `before` (a cursor) and
        none older than `after` (one: to refresh what's shown), oldest first;
        "older": the cursor for the page before it, or None}."""
        iid = identity
        got, more = self.chat.conversation_page(iid, limit, _cursor(before), _cursor(after))
        return {"messages": [self._msg(m) for m in got], "older": _cursor_of(got) if more else None,
                "from": _cursor_of(got)}

    @api(read_only=True)
    def find_message(self, conv: Conversation, ref: str) -> dict | None:
        """One message of a conversation or group, by its ref (for a reply or an edit of one not shown)."""
        try:
            x = self.chat._find(conv, bytes.fromhex(ref))
        except ValueError:
            return None
        if x is None or x.get("deleted") or "notice" in x:
            return None
        return self._msg(self.chat._shown(x))

    @api(read_only=True)
    def messages_missing(self) -> bool:
        """This device was restored without its messages (`Repo.private_missing`)."""
        return self.repo.private_missing

    @api
    def restart_messages(self) -> dict:
        """Start this device's messages again (`Repo.restart_private`):
        {"elsewhere": whether another device will send the box's keys}."""
        return {"elsewhere": self.repo.restart_private(self.client.private_vault_anew())}

    @api
    def start_new_box(self):
        """(No device or backup key holds the box's keys.) A new box: what
        the old keys sealed stays unreadable."""
        self._require_admin("start a new box")
        self.repo.start_new_box()

    @api(read_only=True)
    def search_messages(self, q: str, limit: int = 20, before: str | None = None, wait: float = 8.0) -> dict:
        """Messages, circle posts and room messages with every word of `q`,
        as they read now, newest first, from this device's own index
        (`chat.search`) and, if this device searches on another of yours,
        from that one's too. {"results": [{"kind": "person" | "group" |
        "circle" | "room", "id" (what opens it), "name", "text", "at",
        "mine", "open" (its place in its chat, or None)}], "more": the
        `before` for more, or None, "remote": None (none asked), "ok", or
        "unreachable"}."""
        if not q.strip():
            return {"results": [], "more": None, "remote": None}
        cursor = None
        if before:
            at, _, h = before.partition(".")
            try:
                cursor = (int(at), bytes.fromhex(h))
            except ValueError:
                cursor = None
        search = self.chat.search
        rid, remote = None, None
        if search.policy()["remote"]:
            try:
                rid = search.ask(q, limit, cursor)
            except Exception:  # noqa: BLE001 -- (unreachable, or its keys not here yet: this device's alone)
                remote = "unreachable"
        got, more = search.results(q, limit, cursor)
        if rid is not None:
            answer, deadline = None, time.monotonic() + wait
            while answer is None and time.monotonic() < deadline:
                with contextlib.suppress(Exception):  # (try again until the deadline)
                    search.collect()
                answer = search.answer_to(rid)
                if answer is None:
                    time.sleep(0.25)
            remote = "unreachable" if answer is None else "ok"
            if answer is not None:
                seen = {(r["kind"], r["id"], r["text"], r["at"]) for r in got}
                got += [r for r in answer["results"] if (r["kind"], r["id"], r["text"], r["at"]) not in seen]
                got.sort(key=lambda r: tuple(r["place"]), reverse=True)
                more = more or answer["more"]
                if len(got) > limit:
                    got, more = got[:limit], tuple(got[limit - 1]["place"])
        out = [{k: v for k, v in r.items() if k != "place"} for r in got]
        return {"results": out, "more": f"{more[0]}.{bytes(more[1]).hex()}" if more else None, "remote": remote}

    @api(read_only=True)
    def search_hosts(self) -> list[dict]:
        """Your other devices that could search for this one: [{"wid", "label"}]."""
        return self.chat.search.hosts()

    @api(read_only=True)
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

    @api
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

    @api(read_only=True)
    def search_policy(self) -> dict:
        """What this device indexes for search, and about how much room it takes:
        {"messages", "circles", "rooms" (bools), "days", "max_mb" (None: no
        limit), "bytes"}."""
        u = self.chat.search.usage()
        return {**u["policy"], "bytes": u["bytes"]}

    @api
    def set_search_policy(self, messages: bool, circles: bool, rooms: bool, days: int | None,
                          max_mb: int | None, remote: str | None = None, answer: bool = True) -> dict:
        """Change what this device indexes, which of your devices it also
        searches on, and whether it answers theirs (`chat.search.Search.set_policy`)."""
        self.chat.search.set_policy(messages=messages, circles=circles, rooms=rooms, days=days, max_mb=max_mb,
                                    remote=remote or None, answer=answer)
        return self.search_policy()

    @api
    def mark_read(self, conv: Conversation):
        self.chat.mark_read(conv)

    @api(read_only=True)
    def chat_health(self, conv: Conversation) -> dict:
        """{"state": "ok" | "catching-up" | "waiting" | "stuck", "unopened": n}: whether this
        device can read the conversation (see `Messenger.health`)."""
        return self.chat.health(conv)

    @api
    def fix_chat(self, conv: Conversation) -> str:
        """Ask again now for messages that couldn't be opened, or to be added back to a group."""
        return self.chat.fix(conv)

    @api
    def dismiss_unopened(self, mid: HexBytes) -> bool:
        """Stop trying a message that couldn't be opened."""
        return self.chat.dismiss_unopened(mid)

    @api(read_only=True)
    def chat_away(self) -> dict | None:
        """{"from", "to"} (ms) if this device was away long enough that some messages may be gone."""
        return self.chat.away()

    @api
    def dismiss_away(self):
        self.chat.dismiss_away()

    @api
    def react_message(self, conv: Conversation, ref: HexBytes, key: str, on: bool = True):
        self.chat.react_message(conv, ref, key, bool(on))

    @api
    def edit_message(self, conv: Conversation, ref: HexBytes, text: str):
        self.chat.edit_message(conv, ref, text)

    @api
    def delete_message(self, conv: Conversation, ref: HexBytes):
        """Delete a message of yours for everyone (their devices drop it)."""
        self.chat.delete_message(conv, ref)

    @api(read_only=True)
    def groups(self) -> dict:
        """{"groups": [{"id", "name", "members", "at", "last", "unread", "kind"}],
        "can_create", "kind"}: "kind" of a new group is "mls" with a sequencer
        among your services, else "static" (no live service needed)."""
        return {"can_create": self.chat.can_create_groups(), "kind": self.chat.group_kind(),
                "groups": [{"id": g["id"], "name": g["name"], "members": len(g["members"]), "at": g["at"],
                            "last": g["last"], "unread": g["unread"], "kind": g["kind"]} for g in self.chat.groups()]}

    @api(read_only=True)
    def group(self, gid: str, limit: int | None = None, before: str | None = None, after: str | None = None) -> dict:
        """{"id", "name", "code", "members": [{"identity", "name", "me"}],
        "messages": [{"id", "at", "mine", "text", "from", "name"} or {"id",
        "at", "notice"}] (all, or a page: as `conversation_page`), "older"}."""
        g = self.chat.group(gid)
        me = self.repo.iid
        members = [{"identity": identity_text(i), "name": self.app.name(i) or "", "me": i == me}
                   for i in g["members"]]
        msgs = []
        got, more = self.chat.group_page(gid, limit, _cursor(before), _cursor(after))
        older, first = _cursor_of(got) if more else None, _cursor_of(got)
        for m in got:
            name = self.app.name(m["from"]) or "" if "from" in m else None
            m = self._msg(m)
            if name is not None:
                m["name"] = name
            msgs.append(m)
        return {"id": g["id"], "name": g["name"], "code": g["code"], "space": bool(g.get("space")), "members": sorted(
            members, key=lambda x: (not x["me"], x["name"].lower() or x["identity"])), "messages": msgs,
            "older": older, "from": first}

    @api
    def create_group(self, name: str, identities: list[str]) -> dict:
        """An end-to-end encrypted group (MLS, C.B.9) with you and people you follow."""
        return {"id": self.chat.create_group(name, [parse_identity(i.strip()) for i in identities])}

    @api
    def send_group(self, gid: str, text: str, reply: HexBytes | None = None, images: list[dict] = ()):
        self.chat.send_group(gid, text, reply, _images(images))

    @api
    def group_add(self, gid: str, identity: IdentityId):
        self.chat.group_add(gid, identity)

    @api
    def group_remove(self, gid: str, identity: IdentityId):
        self.chat.group_remove(gid, identity)

    @api
    def leave_group(self, gid: str):
        self.chat.leave_group(gid)

    # --- every chat in one list -------------------------------------------------------------

    @api(read_only=True)
    def chats(self, kind: str | None = None) -> list[dict]:
        """Conversations, groups and rooms, most recent activity first:
        [{"kind": "person" | "group" | "room", "id" (identity, group id or
        room id, as text), "name", "at", "last", "new" (how many new),
        "to_me" (of them, for me: in a room, replies to me and mentions),
        "private"}]; `kind`: only those. Rooms follow the preference
        "rooms_in_list" ("all", or "to_me": only with something new for me)."""
        out = []
        for c in self.chat.chats(kind or None):
            if c["kind"] == "room" and self.withheld is not None:  # (what this server doesn't carry)
                if owner_of(c["id"]) != self.repo.iid and self._withheld(c["id"]) is not None:
                    continue
                last = c.get("last_id")
                if last and owner_of(last) != self.repo.iid and self._withheld(last) is not None:
                    c = {**c, "last": ""}
            cid = identity_text(c["id"]) if c["kind"] == "person" else \
                object_text(c["id"]) if c["kind"] == "room" else c["id"]
            out.append({**{k: v for k, v in c.items() if k != "last_id"}, "id": cid})
        return out

    @api
    def receive(self, everyone: bool = False) -> dict:
        """What's new in chat only: the sites of the people I'm talking with
        (`everyone`: of everyone I follow too, who may start a conversation),
        my inbox and groups, and the logs of the rooms I'm in -- a light
        check, often, while a chat is open. {"changed": whether anything
        arrived, "unread": chats with something new for me}."""
        before = self.chat.mark()
        self.app.sync(only=None if everyone else self.chat.peers())
        return {"changed": self.chat.mark() != before, "unread": self.unread()}

    @api(read_only=True)
    def unread(self) -> int:
        """Chats with something new for me (a room: replies to me and mentions)."""
        return sum(1 for c in self.chat.chats() if (c["to_me"] if c["kind"] == "room" else c["new"]))

    @api
    def set_rooms_in_list(self, mode: str) -> dict:
        self.chat.set_rooms_in_list(mode)
        return self.preferences()

    @api
    def mark_room_read(self, rid: ObjectId):
        self.chat.rooms.mark_read(rid)

    # --- public rooms (chat.rooms) -----------------------------------------------------------

    @api(read_only=True)
    def rooms(self) -> dict:
        """{"can_create": (a sequencer among my services), "rooms": [{"id",
        "name", "about", "code", "owner"}]}: rooms not read yet have no name."""
        r = self.chat.rooms
        out = []
        for rid in r.joined():
            rec = r.room(rid) or {}
            out.append({"id": object_text(rid), "name": rec.get("name", ""), "about": rec.get("about", ""),
                        "code": r.code(rid), "owner": identity_text(owner_of(rid))})
        return {"can_create": self.repo.authority.service("sequencer") is not None,
                "rooms": sorted(out, key=lambda x: (x["name"].lower(), x["id"]))}

    @api(read_only=True)
    def room(self, rid: ObjectId, limit: int | None = None, before: str | None = None, after: str | None = None) -> dict:
        """{"id", "name", "about", "code", "owner", "ready", "messages": [{"id",
        "from", "name", "at", "text", "edited", "mine", "reply": {"id",
        "name", "text"}, "reactions": {key: {"n", "mine", "names"}}}] (all, or
        a page: as `conversation_page`), "older"}."""
        r, room = self.chat.rooms, rid
        if room not in r.joined():
            raise ValueError("you're not in that room")
        me, name = self.repo.iid, self.app.name
        withheld = self._withheld(room)
        if withheld is not None and owner_of(room) != me:  # (its owner is shown it, and why)
            raise ValueError("Not available on this server.")
        rec = r.room(room) or {}
        mod = bool(rec) and r.is_mod(room)
        msgs, more = r.page(room, limit, _cursor(before), hidden=mod, after=_cursor(after))
        older, first = _cursor_of(msgs) if more else None, _cursor_of(msgs)
        by_id = {m["id"]: m for m in msgs}

        def gone(m) -> bool:  # (someone else's, that this server doesn't carry)
            return not m["mine"] and self._withheld(m["id"]) is not None

        def reply_of(mid):
            if mid not in by_id:  # (on an older page)
                by_id[mid] = r.message(room, mid, hidden=mod)
            rep = by_id[mid]
            return None if rep is None or gone(rep) else rep

        def shown(m):
            rep = reply_of(m["reply"]) if m["reply"] else None
            return {"id": object_text(m["id"]), "from": identity_text(m["from"]), "name": name(m["from"]) or "",
                    "at": m["at"], "text": m["text"], "edited": m["edited"], "mine": m["mine"],
                    "reply": None if m["reply"] is None else {
                        "id": object_text(m["reply"]),
                        "name": "" if rep is None else ("You" if rep["mine"] else name(rep["from"]) or ""),
                        "text": "a message not here" if rep is None else rep["text"]},
                    "reactions": {k: {"n": len(v), "mine": me in v, "names": [name(i) or "someone" for i in v]}
                                  for k, v in m["reactions"].items()},
                    "hidden": m["hidden"], "new": m["new"], "to_me": m["to_me"],
                    "images": [{**i, "id": object_text(i["id"])} for i in m.get("images", [])], "link": m.get("link"),
                    "withheld": self._withheld(m["id"]) if m["mine"] else None}

        def who(iids):
            return sorted(({"identity": identity_text(i), "name": name(i) or ""} for i in iids),
                          key=lambda x: (x["name"].lower(), x["identity"]))

        mods = r.mods(room) if rec else {}
        banned = r.moderation(room)[1] if rec else set()
        return {"id": object_text(room), "name": rec.get("name", ""), "about": rec.get("about", ""),
                "code": r.code(room), "owner": identity_text(owner_of(room)), "ready": bool(rec),
                "listed": rec.get("listed", True) is not False,
                "mine": owner_of(room) == me, "mod": mod, "mods": who(set(mods) - {owner_of(room)}),
                "banned": who(banned) if mod else [],
                "people": who(set(r.people(room)) - set(mods) - banned - {me}) if mod else [],
                "messages": [shown(m) for m in msgs if not gone(m)],
                "older": older, "from": first, "withheld": withheld}

    @api(read_only=True)
    def room_message(self, rid: ObjectId, mid: ObjectId) -> dict | None:
        """One message of a room, by its id (for a reply to one not shown)."""
        r, room = self.chat.rooms, rid
        m = r.message(room, mid, hidden=bool(r.room(room)) and r.is_mod(room))
        if m is None or not m["mine"] and self._withheld(m["id"]) is not None:
            return None
        name = self.app.name
        return {"id": object_text(m["id"]), "from": identity_text(m["from"]), "name": name(m["from"]) or "",
                "at": m["at"], "text": m["text"], "mine": m["mine"], "edited": m["edited"], "reactions": {},
                "reply": None, "hidden": m["hidden"], "images": [], "link": None,
                "withheld": self._withheld(m["id"]) if m["mine"] else None}

    @api
    def create_room(self, name: str, about: str = "", listed: bool = True) -> dict:
        """A public room (anyone can read it), ordered by your sequencer;
        `listed`: in its list of rooms (else found by its address only)."""
        return {"id": object_text(self.chat.rooms.create(name, about, bool(listed)))}

    @api(read_only=True)
    def listed_rooms(self) -> list[dict]:
        """The rooms your sequencer lists (each checked against its owner's
        site): [{"id", "code", "name", "about", "owner", "at", "joined"}]."""
        joined = self.chat.rooms.joined()
        return [{"id": object_text(x["room"]), "code": x["code"], "name": x["name"], "about": x["about"],
                 "owner": identity_text(x["owner"]), "at": x["at"], "joined": x["room"] in joined}
                for x in self.chat.rooms.listed()]

    @api
    def room_hide(self, rid: ObjectId, msg: ObjectId, on: bool = True):
        self.chat.rooms.hide(rid, msg, bool(on))

    @api
    def room_ban(self, rid: ObjectId, identity: IdentityId, on: bool = True):
        self.chat.rooms.ban(rid, identity, bool(on))

    @api
    def room_mod(self, rid: ObjectId, identity: IdentityId, on: bool = True):
        self.chat.rooms.set_mod(rid, identity, bool(on))

    @api
    def join_room(self, code: str) -> dict:
        return {"id": object_text(self.chat.rooms.join(code))}

    @api
    def leave_room(self, rid: ObjectId):
        self.chat.rooms.leave(rid)

    @api
    def say(self, rid: ObjectId, text: str, reply: ObjectId | None = None, images: list[dict] = ()) -> str:
        return object_text(self.chat.rooms.say(rid, text,
                                               reply, _images(images)))

    @api(read_only=True)
    def message_image(self, conv: str, ref: str, i: int) -> dict | None:
        """{"data": base64, "mime"} of a message's `i`th image (a conversation
        or group: sealed, opened here; a room: `ref` is the message's id)."""
        conv = conv.strip()
        if conv.startswith("c1o"):  # a room
            room = parse_object(conv)
            m = self.chat.rooms.message(room, parse_object(ref), hidden=self.chat.rooms.is_mod(room))
            img = m["images"][i] if m and 0 <= i < len(m["images"]) else None
            got = img and self.chat.rooms.image(room, parse_object(ref), img["id"])
        else:
            got = self.chat.image(self._conv(conv), bytes.fromhex(ref), int(i))
        if not got:
            return None
        return {"data": base64.b64encode(got[0]).decode(), "mime": got[1]}

    @api
    def room_react(self, rid: ObjectId, msg: ObjectId, key: str, on: bool = True):
        self.chat.rooms.react(rid, msg, key, bool(on))

    @api
    def room_edit(self, msg: ObjectId, text: str):
        self.chat.rooms.edit(msg, text)

    @api
    def room_delete(self, msg: ObjectId):
        self.chat.rooms.delete(msg)

    @api(read_only=True)
    def delivery(self, identity: IdentityId) -> dict:
        iid = identity
        auth = self.repo.dm.authority(iid)
        return {"mode": self.repo.dm.delivery(iid), "inbox": bool(auth and auth.service("inbox"))}

    @api
    def send_message(self, identity: IdentityId, text: str, reply: str | None = None, images: list[dict] = ()):
        """End-to-end encrypted to every device of theirs and yours (C.B.7).
        `reply`: the ref of the message this answers; `images`: [{"data":
        base64, "alt"}], sealed (C.B.3)."""
        self.chat.send_message(identity, text, bytes.fromhex(reply) if reply else None,
                               _images(images))

    @api
    def labelers(self) -> list[dict]:
        """[{"identity", "name", "location", "actions"}]: whose labels I apply."""
        app = self.app
        return [{"identity": identity_text(i), "name": app.name(i), "location": (v["locations"] or [""])[0],
                 "actions": v["actions"]} for i, v in app.labelers().items()]

    @api
    def set_labeler(self, identity: IdentityId, location: str | None = None, actions: dict | None = None, on: bool = True):
        """Apply a labeler's labels (C.A.5): {value: hide|warn|blur|show} over the defaults."""
        self.app.set_labeler(identity, normalize_location(location) if location else None,
                             actions, bool(on))
        return self.labelers()

    @api
    def report(self, subject: str, reason: str, note: str | None = None) -> int:
        """Report a post (c1o…) or an account (c1i…) to my labelers, encrypted. Returns how many got it."""
        return len(self.app.report(_subject(subject), reason, note))

    @api
    def label(self, subject: str, value: str, on: bool = True, note: str | None = None) -> list[str]:
        """Label a post or an account (for whoever applies my labels), or
        withdraw it; returns my labels on it."""
        value = value.strip()
        if not 0 < len(value) <= 64:
            raise ValueError("a label is a word or two")
        self.app.label(_subject(subject), value, bool(on), note)
        return self.my_labels(subject)

    @api
    def my_labels(self, subject: str) -> list[str]:
        return self.app.my_labels(_subject(subject))

    @api
    def set_labeling(self, on: bool):
        """Offer a Label action on others' posts and accounts."""
        self.app.set_labeling(bool(on))
        return self.preferences()

    @api
    def reports(self) -> list[dict]:
        """Reports sent to me: [{"from", "name", "at", "subject", "reason", "note"}], newest first."""
        from coulomb.aggregate import REPORT

        from chat.history import of

        out, h = [], of(self.repo)
        for conv, _ in h.conversations():
            if not isinstance(conv, bytes):
                continue
            for x in h.messages(conv):
                inner = x["inner"]
                if inner.get("type") == REPORT and x["from"] != self.app.me and isinstance(inner.get("subject"), bytes):
                    out.append({"from": identity_text(x["from"]), "name": self.app.name(x["from"]), "at": x["at"],
                                "subject": _subject_text(inner["subject"]), "reason": str(inner.get("reason", "")),
                                "note": str(inner.get("note", ""))})
        return sorted(out, key=lambda r: r["at"], reverse=True)

    @api
    def mute(self, identity: IdentityId, on: bool = True):
        """Hide an account from Home and notifications (private, in the box)."""
        self.app.mute(identity, bool(on))

    @api
    def bookmark(self, eid: ObjectId, on: bool = True):
        """Bookmark a post (private, in the box); route ["bookmarks"] lists them."""
        self.app.bookmark(eid, bool(on))

    @api
    def sync(self) -> int:
        """Fetch followed accounts; returns how many new entries arrived."""
        reps = self.app.sync()
        if self.settings.get("joining"):
            try:
                self._finish_join()
            except Exception:  # noqa: BLE001, S110 -- tried again at the next sync
                pass
        changed = any(getattr(r, k, None) for r in reps.values() for k in ("added", "updated", "deleted"))
        if changed and self.state() == "ready":
            # what arrived can change my pages (replies to my posts, reactions): render them, so the next
            # flush publishes them -- else they'd wait for my next change of my own
            self.app.render()
        return sum(len(getattr(r, "added", ()) or ()) for r in reps.values())

    @api(read_only=True)
    def timeline(self, n: int = 50) -> list[Post]:
        app = self.app
        out = []
        for e in app.timeline(n):
            rec = e.record or {}
            out.append(Post(object_text(e.id), app.name(e.owner), e.created or 0,
                            str(rec.get("text", "↻ repost")), e.owner == app.me))
        return out


def _images(images) -> list[tuple[bytes, str]]:
    """[(bytes, alt)] from the UI's [{"data": base64, "alt"}]."""
    return [(_unb64(i.get("data")), i.get("alt") or "") for i in images or ()]


def _cid(text: str) -> bytes:
    try:
        cid = bytes.fromhex(text)
    except (TypeError, ValueError):
        cid = b""
    if len(cid) != 16:
        raise ValueError("not a circle")
    return cid


def _unb64(data) -> bytes:
    if not isinstance(data, str):
        raise TypeError("image data must be base64 text")
    try:
        return base64.b64decode(data, validate=True)
    except ValueError:
        raise ValueError("image data isn't valid base64") from None


def parse_recovery_key(text: str, what: str = "a recovery key") -> bytes:
    t = "".join(text.split()).lower()
    try:
        seed = bytes.fromhex(t)
    except ValueError:
        seed = b""
    if len(seed) != 32:
        raise ValueError(f"{what} is 64 hexadecimal characters")
    return seed


def serving(destinations: list[dict], location: str) -> list[dict]:
    """The first destination (the home) serves the site address given at setup."""
    return [{**d, "location": d.get("location") or location} if i == 0 else d for i, d in enumerate(destinations)]


def normalize_location(location: str) -> str:
    location = location.strip()
    if not location:
        raise ValueError("enter your site address")
    return location if location.endswith("/") else location + "/"


def parse_iid(identity: str) -> bytes:
    return parse_identity(identity.strip())


__all__ = ["Profile", "classify", "normalize_location", "parse_iid"]


def _cursor(text: str | None) -> tuple[int, bytes] | None:
    """A page's place, from its text ("<at>.<id hex>"); None for none (or a bad one)."""
    if not text:
        return None
    at, _, h = str(text).partition(".")
    try:
        return int(at), bytes.fromhex(h)
    except ValueError:
        return None


def _unhidden(v: dict, hidden) -> dict:
    """A view without the cards the server doesn't carry (a reply tree loses
    the branch; a page about one shows nothing). The viewer's own posts stay:
    the author is shown them, marked (web_social.Links.note)."""
    def gone(c) -> bool:
        if not isinstance(c, dict):
            return False
        for x in (c, *(y for y in c.values() if isinstance(y, dict))):
            if x.get("mine"):
                continue
            t = x.get("id")
            if isinstance(t, str) and t.startswith("c1o"):
                try:
                    if hidden(parse_object(t)):
                        return True
                except ValueError:
                    pass
        return False

    def tree(nodes):
        return [{**n, "replies": tree(n.get("replies") or [])} for n in nodes if not gone(n.get("card"))]

    out = dict(v)
    for k in ("cards", "replies", "ancestors", "more"):
        if isinstance(out.get(k), list):
            out[k] = [c for c in out[k] if not gone(c)]
    if isinstance(out.get("tree"), list):
        out["tree"] = tree(out["tree"])
    if isinstance(out.get("notes"), list):
        out["notes"] = [n for n in out["notes"] if not any(gone(x) for x in (n, *n.values()) if isinstance(x, dict))]
    if gone(out.get("focus")):
        out.update(focus=None, ancestors=[], replies=[], tree=[], more=[])
    return out


def _cursor_of(items: list[dict]) -> str | None:
    """The place of the oldest item shown (a notice has none)."""
    x = next((x for x in items if "notice" not in x and isinstance(x.get("id"), bytes)), None)
    return f"{x['at']}.{x['id'].hex()}" if x else None
