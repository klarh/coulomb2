"""What the app does, independent of any UI toolkit (tested headless).

A `Client` is one installation of the app (one browser profile, one phone
app, one desktop data directory). It holds any number of identities, each a
`profile.Profile` in its own directory with its own repo, destinations and
secrets:

    <base>/
      client.json          which identity was used last (no secrets)
      master.*             the master key's local part (see `secrets`)
      profiles/<pid>/      one identity (see `profile`)

One device master key (the platform keystore; in a browser, one passphrase)
seals every identity's keys and secrets; each identity's secrets are bound
to it (the sealing's associated data names it), so they can't be swapped.

The UI calls the methods in `CLIENT_METHODS` and `PROFILE_METHODS` by name
(off the UI thread: a worker thread natively, a Web Worker in a browser),
with plain JSON-able arguments and results. Identity-scoped methods take the
identity's id first: the UI says which identity it means, so switching
identities never races a call in flight.
"""

from __future__ import annotations

import hmac
import json
import os
import sys
import time
from pathlib import Path

from coulomb.ids import b32
from coulomb.repo import SAME, Repo, RepoError
from coulomb.sync import SyncError
from coulomb.transport import Fetcher, HttpFetcher
from coulomb.vault import Vault, write_atomic

from . import destinations as dst
from .models import Post
from .profile import Profile, normalize_location, now_ms, parse_iid
from .secrets import (
    PassphraseMaster,
    SecretsError,
    platform_master,
    platform_private_master,
)

WEB = sys.platform == "emscripten"

CLIENT_METHODS = {"overview", "security", "unlock", "private_state", "unlock_private", "lock_private", "app_hidden",
                  "app_shown", "set_private_lock",
                  "change_passphrase", "create", "create_from_invite", "join", "join_with_code", "recover", "remove_identity",
                  "use", "flush"}
PROFILE_METHODS = {"whoami", "check_grant", "grant", "install_admin", "add_device_code", "cancel_device_code",
                   "device_requests", "inspect_request", "approve_device", "set_device_box", "post", "follow", "following", "sync", "timeline",
                   "status", "destinations", "add_destination", "update_destination", "remove_destination",
                   "locations", "add_location", "remove_location", "set_primary_location",
                   "view", "blob", "like", "repost", "delete", "about", "set_profile", "devices", "revoke_device",
                   "replace_controller", "unfollow", "preferences", "set_public_follows", "set_syndication", "set_aggregate", "aggregator", "set_aggregator", "labelers", "set_labeler", "report", "label", "reports", "my_labels", "set_labeling", "mute", "bookmark",
                   "conversations", "conversation", "conversation_page", "find_message", "room_message",
                   "send_message", "set_message_backup", "set_push_channel",
                   "save_draft", "drafts", "delete_draft", "set_witnesses", "services", "set_services",
                   "set_delivery", "delivery", "box_backup", "set_box_backup", "restore_box",
                   "groups", "group", "create_group", "send_group", "group_add", "group_remove", "leave_group",
                   "edit_post", "react", "mark_read", "react_message", "edit_message", "delete_message",
                   "set_push", "push_info",
                   "rooms", "room", "create_room", "join_room", "leave_room", "say", "room_react", "room_edit",
                   "room_delete", "listed_rooms", "room_hide", "room_ban", "room_mod",
                   "chats", "set_rooms_in_list", "mark_room_read", "receive", "unread", "unseen", "message_image",
                   "circles", "circle", "circle_create", "circle_add", "circle_remove", "circle_admin",
                   "circle_rotation", "circle_leave", "spaces", "circle_of",
                   "circle_invites", "circle_join", "chat_health", "fix_chat", "dismiss_unopened", "chat_away", "dismiss_away", "search_messages", "set_search_policy", "search_policy", "search_hosts",
                   "messages_missing", "restart_messages", "start_new_box"}
READ_ONLY = {"overview", "security", "private_state", "whoami", "timeline", "status", "destinations", "following", "locations",
             "view", "blob", "about", "devices", "preferences", "conversations", "conversation", "conversation_page",
             "find_message", "room_message", "drafts", "services", "delivery",
             "box_backup", "groups", "group", "rooms", "room", "listed_rooms", "chats", "unread", "unseen", "message_image",
             "circles", "circle", "spaces", "circle_of", "chat_health", "chat_away", "circle_invites",
             "search_messages", "messages_missing", "search_policy", "search_hosts"}


class Locked(RuntimeError):
    """The master key isn't available yet (a browser: give the passphrase)."""


PRIVATE_LOCK_MINUTES = 30  # default time in the background before the private tier closes (C.K.4)
PRIVATE_LOCK_CHOICES = (1, 5, 30, 60, 240, 1440)  # (minutes; set_private_lock takes any of these)


def new_pid() -> str:
    return "p" + b32(os.urandom(5))


class Client:
    def __init__(self, base: str | Path, fetcher: Fetcher | None = None, github_request=None, master="platform",
                 private_master=None):
        self.base = Path(base)
        self.fetcher = fetcher or HttpFetcher()
        self.github_request = github_request  # tests: an in-memory GitHub
        self.service_net = None  # posts to live services (C.B.9); None: HTTP (tests: coulomb.services.LocalNet)
        self.aggregator = None  # the aggregator profiles use unless they choose one (the web: its server's)
        self.projections: list = []  # more projections for each identity's app: callables app -> projection
        self.master = platform_master(self.base) if master == "platform" else master
        self._vault: Vault | None = None
        # the private tier's own master (C.K.4), where the platform ties one to the user; None: the everyday one
        self.private_master = platform_private_master(self.base) if master == "platform" else private_master
        self._private_vault: Vault | None = None
        self._hidden_at: float | None = None  # (when the app went to the background)
        self._profiles: dict[str, Profile] = {}
        self.folders = self.base / "folders"  # shadow copies of browser folders (webfolder)
        self._adopt_single_identity_layout()

    # --- identities --------------------------------------------------------------------------

    def ids(self) -> list[str]:
        root = self.base / "profiles"
        if not root.is_dir():
            return []
        found = [p.name for p in root.iterdir() if (p / "profile.json").exists()]
        return sorted(found, key=lambda pid: (self.profile(pid).settings.get("created", 0), pid))

    def profile(self, pid: str) -> Profile:
        if pid not in self._profiles:
            p = Profile(self, pid)
            if not (p.base / "profile.json").exists():
                raise ValueError(f"no identity {pid} on this device")
            self._profiles[pid] = p
        return self._profiles[pid]

    @property
    def _client_settings(self) -> dict:
        p = self.base / "client.json"
        return json.loads(p.read_text()) if p.exists() else {}

    def use(self, pid: str):
        """Remember `pid` as the identity shown first next time."""
        self.profile(pid)
        self.base.mkdir(parents=True, exist_ok=True)
        write_atomic(self.base / "client.json", json.dumps({**self._client_settings, "active": pid}).encode(),
                     mode=0o644)

    def overview(self) -> dict:
        """Everything the UI needs to start: "new" (no identity yet),
        "locked" (a browser: passphrase needed) or "ready"; whether creating
        an identity needs a passphrase; the identities and the last used."""
        ids = self.ids()
        state = "new" if not ids else ("ready" if self._try_vault() else "locked")
        active = self._client_settings.get("active")
        return {"state": state, "needs_passphrase": self.master is None and self._vault is None,
                "security": self.security(),
                "identities": [self.profile(p).summary() for p in ids] if state == "ready" else [],
                "active": active if active in ids else (ids[0] if ids else None)}

    def _new_profile(self, run, destinations: list[dict], passphrase: str | None):
        """Make a profile directory and run `run(profile)` in it; on failure
        nothing is left behind."""
        if passphrase and self._vault is None:
            if self.ids():
                raise Locked("unlock first: this device already has identities")
            self.set_passphrase(passphrase)
        self.vault(create=True)
        for d in destinations:
            dst.normalize(d)  # check every destination before creating anything
        p = Profile(self, new_pid())
        try:
            out = run(p)
        except BaseException:
            p.close()
            p.remove_files()
            raise
        p._save(created=now_ms())
        self.use(p.pid)
        return p.pid, out

    def create(self, name: str, location: str, destinations: list[dict] = (), bio: str | None = None,
               passphrase: str | None = None) -> dict:
        """A new identity. Returns {"id", "recovery"}: the recovery keys (hex)
        must be stored offline by the user -- they are the last resort.
        `passphrase`: the first identity in a browser (it protects them all).
        Nothing is published yet: `flush` does that."""
        location = normalize_location(location)
        name = name.strip() or "anonymous"
        pid, rec = self._new_profile(lambda p: p.create(name, location, list(destinations), bio),
                                     list(destinations), passphrase)
        return {"id": pid, "recovery": rec}

    def create_from_invite(self, name: str, invite: str, site: str = "", bio: str | None = None,
                           passphrase: str | None = None) -> dict:
        """A new identity on a content host, from an invite link
        (`coulomb-serve invite` printed it): its site, and the server's inbox,
        prekeys, sequencer and push service, set up in one go. `site`: the
        name (empty: the one the invite suggests). Returns {"id", "recovery",
        "location"}."""
        from coulomb.host import parse_invite, resolve_invite

        inv = resolve_invite(parse_invite(invite), self.fetcher)
        return self.create_hosted(name, inv, site, bio, passphrase)

    def create_hosted(self, name: str, inv: dict, site: str = "", bio: str | None = None,
                      passphrase: str | None = None) -> dict:
        """The same, from what `coulomb.host.resolve_invite` gives (or the
        server, in-process: `coulomb.serve.hosted_invite`)."""
        site = (site or inv["name"] or "").strip().lower()
        if not site:
            raise ValueError("choose a name for your site (letters, digits and -)")
        name = name.strip() or "anonymous"
        pid, rec = self._new_profile(lambda p: p.create_hosted(name, inv, site, bio), [], passphrase)
        return {"id": pid, "recovery": rec, "location": self.profile(pid).repo.authority.locations[0]}

    def join_with_code(self, code: str, label: str = "phone", passphrase: str | None = None) -> dict:
        """Join an identity with the add-device code another device of yours
        made (Devices → Add a device): everything comes from the code. The
        request goes back by itself when the identity has an inbox; else
        it's returned for pasting. Returns {"id", "request", "sent", "words"}:
        the words show on both devices."""
        from coulomb.ids import identity_text
        from coulomb.pairing import parse_code

        c = parse_code(code)
        text = identity_text(c["iid"])
        if any(self.profile(p).settings.get("identity") == text for p in self.ids()):
            raise ValueError("this identity is already on this device")
        location = normalize_location(c["location"])
        dests = [dict(d) for d in c["destinations"]]
        pid, req = self._new_profile(lambda p: p.join(c["iid"], location, dests, label), dests, passphrase)
        out = self.profile(pid).send_join_request(c["key"], req)
        return {"id": pid, "request": req, **out}

    def join(self, identity: str, location: str, destinations: list[dict] = (), label: str = "phone",
             passphrase: str | None = None) -> dict:
        """Join an identity from another device. Returns {"id", "request"}:
        the request to paste into an admin device."""
        location = normalize_location(location)
        iid = parse_iid(identity)
        text = identity.strip()
        if any(self.profile(p).settings.get("identity") == text for p in self.ids()):
            raise ValueError("this identity is already on this device")
        pid, req = self._new_profile(lambda p: p.join(iid, location, list(destinations), label),
                                     list(destinations), passphrase)
        return {"id": pid, "request": req}

    def recover(self, identity: str, location: str, recovery_key: str, destinations: list[dict] = (),
                passphrase: str | None = None) -> dict:
        """Every device lost (or one stolen): set up this device for the
        identity with its recovery key. This device becomes the controller
        and the only admin and publisher; other devices' writers end at what
        they published. Nothing is published until `flush` (the home
        destination's credentials must be given here). Returns {"id",
        "recovery"}: the key used is spent; the new one replaces it."""
        location = normalize_location(location)
        iid = parse_iid(identity)
        if any(self.profile(p).settings.get("identity") == identity.strip() for p in self.ids()):
            raise ValueError("this identity is already on this device: replace the controller from Devices")
        if not destinations:
            raise ValueError("give the home destination: recovering publishes a new identity file there")
        pid, rec = self._new_profile(lambda p: p.recover(iid, location, list(destinations), recovery_key),
                                     list(destinations), passphrase)
        return {"id": pid, "recovery": rec}

    def remove_identity(self, pid: str):
        """Forget an identity on this device: its keys, store and secrets
        here are deleted (its site and other devices are untouched)."""
        p = self.profile(pid)
        p.close()
        p.remove_files()
        del self._profiles[pid]
        if self._client_settings.get("active") == pid:
            rest = self.ids()
            write_atomic(self.base / "client.json",
                         json.dumps({**self._client_settings, "active": rest[0] if rest else None}).encode(),
                         mode=0o644)

    def flush(self, pid: str | None = None) -> dict:
        """Publish what's pending, for one identity or all of them; returns
        {pid: status}. Never raises for network trouble (it's in the status)."""
        if not self._try_vault():
            return {}
        return {p: self.profile(p).flush() for p in ([pid] if pid else self.ids())}

    # --- secrets -----------------------------------------------------------------------------

    def private_vault(self, create: bool = False):
        """The private tier's vault (C.K.4): SAME where it shares the everyday
        master; None while the user hasn't unlocked it (or, without
        `create`, before it exists)."""
        if self.private_master is None:
            return SAME
        if self._private_vault is None:
            try:
                key = self.private_master.load()
                if key is None and create:
                    key = self.private_master.create()
            except SecretsError:  # (SecretsLocked: the user first; else restored elsewhere: `private_missing`)
                return None
            if key is None:
                return None
            self._private_vault = Vault(key)
        return self._private_vault

    def private_vault_anew(self):
        """(A device restored without its private tier.) The private tier's
        vault to start it again: the key here if it still opens, else a new
        one (a key restored from elsewhere can't be used). Raises Locked
        until the platform has the user."""
        if self.private_master is None:
            return SAME
        from .secrets import SecretsLocked

        try:
            key = self.private_master.load()
        except SecretsLocked:
            raise Locked("unlock this device first") from None
        except SecretsError:
            key = None
        if key is None:
            try:
                key = self.private_master.create()
            except SecretsLocked:
                raise Locked("unlock this device first") from None
        self._private_vault = Vault(key)
        return self._private_vault

    def private_state(self) -> str:
        """"shared" (no separate private tier here), "open" or "locked"."""
        if self.private_master is None:
            return "shared"
        return "open" if self._private_vault is not None else "locked"

    def unlock_private(self):
        """Open the private tier (messages, rooms, circles): raises Locked
        until the platform has the user (a screen unlock, Face ID)."""
        v = self.private_vault(create=True)
        if v is None:
            raise Locked("unlock this device first")
        for p in self._profiles.values():
            if p._app is not None and v is not SAME:
                p._app.repo.unlock_private(v)

    def lock_private(self) -> bool:
        """Close the private tier: its keys and messages leave memory."""
        if self.private_master is None or self._private_vault is None:
            return False
        for p in self._profiles.values():
            if p._app is not None:
                p._app.repo.lock_private()
        self._private_vault = None
        return True

    def app_hidden(self):
        """The app went to the background (or its window was hidden)."""
        self._hidden_at = time.monotonic()

    def app_shown(self):
        """The app is in front again: the private tier closes if it was away
        longer than `private_lock_after` (C.K.4); it stays open while in use."""
        self._lock_if_away()
        self._hidden_at = None

    @property
    def private_lock_after(self) -> float:
        """Seconds in the background before the private tier closes (this device's setting)."""
        return 60 * self._client_settings.get("private_lock_minutes", PRIVATE_LOCK_MINUTES)

    def set_private_lock(self, minutes: int):
        if minutes not in PRIVATE_LOCK_CHOICES:
            raise ValueError(f"one of {PRIVATE_LOCK_CHOICES} minutes")
        self.base.mkdir(parents=True, exist_ok=True)
        write_atomic(self.base / "client.json",
                     json.dumps({**self._client_settings, "private_lock_minutes": minutes}).encode(), mode=0o644)

    def _lock_if_away(self):
        if self._hidden_at is not None and time.monotonic() - self._hidden_at > self.private_lock_after:
            self.lock_private()

    def vault(self, create: bool = False) -> Vault:
        """The device vault. Raises Locked when there is no master key here
        yet (and create is False)."""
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

    def _try_vault(self) -> bool:
        try:
            # plaintext keys from before the vault (and nothing sealed yet): seal them now
            self.vault(create=not any(Repo.keys_sealed(self.profile(p).dir) for p in self.ids()))
        except Locked:
            return False
        return True

    def _migrate(self):
        for pid in self.ids():
            p = self.profile(pid)
            p.migrate(self._vault)
            s = p.settings
            if not s.get("identity") and s.get("ready") and Repo.has_keys(p.dir):  # adopted: fill in
                who = p.whoami()
                p._save(identity=who["identity"], name=p.app.name(p.repo.iid))

    def set_passphrase(self, passphrase: str):
        """(Browser.) Protect this client with a passphrase (before its first identity)."""
        self.master, self._vault = PassphraseMaster(self.base, passphrase), None

    def unlock(self, passphrase: str):
        """(Browser.) Unlock with the passphrase; a wrong one raises ValueError."""
        master = PassphraseMaster(self.base, passphrase)
        try:
            key = master.load()
        except SecretsError:
            raise ValueError("wrong passphrase") from None
        if key is None:  # identities from before passphrases: protect them now
            key = master.create()
        vault = Vault(key)
        if not all(self.profile(p).check_vault(vault) for p in self.ids()):
            raise ValueError("wrong passphrase")
        self.master, self._vault = master, vault
        self._migrate()

    def unlock_key(self, key: bytes):
        """Unlock with the master key itself (the web front end keeps it
        sealed per session); a wrong one raises ValueError."""
        from .secrets import KeyMaster

        vault = Vault(key)
        if not all(self.profile(p).check_vault(vault) for p in self.ids()):
            raise ValueError("wrong passphrase")
        self.master, self._vault = KeyMaster(key), vault
        self._migrate()

    def change_passphrase(self, old: str, new: str):
        """(Browser, web front end.) A new passphrase; the old one must be
        right. Only the wrapping of the master key changes."""
        current = self.master_key()
        try:
            ok = hmac.compare_digest(PassphraseMaster(self.base, old).load() or b"", current)
        except SecretsError:
            ok = False
        if not ok:
            raise ValueError("the current passphrase isn't right")
        try:
            master = PassphraseMaster(self.base, new)
        except SecretsError as e:
            raise ValueError(str(e)) from None
        master.rewrap(current)
        if isinstance(self.master, PassphraseMaster):
            self.master = master

    def master_key(self) -> bytes:
        """The master key in use (the web front end seals it per session)."""
        self.vault()
        key = self.master.load() if self.master else None
        if key is None:
            raise Locked("locked")
        return key

    def security(self) -> dict:
        m = self.master
        return {"store": m.kind if m else "locked", "secure": bool(m and m.secure),
                "private": self.private_state(), "lock_minutes": int(self.private_lock_after // 60),
                "lock_choices": list(PRIVATE_LOCK_CHOICES)}

    # --- the layout before identities were scoped -------------------------------------------

    def _adopt_single_identity_layout(self):
        """<base>/device + app.json (+ secrets.sealed) was one identity: move
        it to profiles/<pid>/. Files only (no key needed); sealing what was
        plaintext and re-keying its secrets happen once the vault opens."""
        old = self.base / "device"
        if not old.is_dir():
            return
        settings = json.loads((self.base / "app.json").read_text()) if (self.base / "app.json").exists() else {}
        p = Profile(self, new_pid())
        p.base.mkdir(parents=True)
        os.replace(old, p.dir)
        if (self.base / "secrets.sealed").exists():
            os.replace(self.base / "secrets.sealed", p.base / "secrets.v0")
        target = settings.get("target") or {}
        dests = [{**target, "id": dst.new_id(), "home": True, "required": True}] if target.get("kind") else []
        p._save(ready=bool(settings.get("ready")), destinations=dests, created=0)
        (self.base / "app.json").unlink(missing_ok=True)


def _delegate(name: str):
    def method(self, pid: str, *args, **kw):
        if name == "sync":
            self._lock_if_away()  # (a background sync while the app's away)
        return getattr(self.profile(pid), name)(*args, **kw)

    method.__name__ = name
    method.__doc__ = getattr(Profile, name).__doc__
    return method


for _name in sorted(PROFILE_METHODS):
    setattr(Client, _name, _delegate(_name))


__all__ = ["CLIENT_METHODS", "PROFILE_METHODS", "READ_ONLY", "Client", "Locked", "Post", "RepoError", "SyncError"]
