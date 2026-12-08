"""Secrets at rest: the vault, sealed repo keys, and the app's master-key
providers and passphrase lock."""

import json
import os

import pytest

from coulomb.repo import Repo, RepoError
from coulomb.transport import DirFetcher
from coulomb.vault import Vault, VaultError
from coulomb_app import secrets
from coulomb_app.controller import Client, Locked
from tests.fake_github import FakeGitHub

LOC = "https://alice.github.io/site/"


def test_vault_roundtrip_tamper_wrong_key_and_aad():
    v = Vault(os.urandom(32))
    for n in (0, 1, 31, 32, 33, 1000):
        data = os.urandom(n)
        blob = v.seal(data, b"role")
        assert v.unseal(blob, b"role") == data
        assert v.seal(data, b"role") != blob  # fresh nonce
    blob = v.seal(b"secret", b"keys")
    with pytest.raises(VaultError):
        v.unseal(blob, b"secrets")  # a sealed file moved into another role
    with pytest.raises(VaultError):
        Vault(os.urandom(32)).unseal(blob, b"keys")
    bad = bytearray(blob)
    bad[20] ^= 1
    with pytest.raises(VaultError):
        v.unseal(bytes(bad), b"keys")
    with pytest.raises(VaultError):
        Vault(b"short")


def test_repo_keys_sealed_and_migrated(tmp_path):
    v = Vault(os.urandom(32))
    repo, _ = Repo.new(tmp_path / "a", ["https://a.example/"], vault=v)
    seed = repo.keys["writer"]
    assert (tmp_path / "a" / "keys.sealed").exists() and not (tmp_path / "a" / "keys.cbor").exists()
    assert seed not in (tmp_path / "a" / "keys.sealed").read_bytes()
    with pytest.raises(RepoError):
        Repo.open(tmp_path / "a")
    with pytest.raises(VaultError):
        Repo.open(tmp_path / "a", vault=Vault(os.urandom(32)))
    again = Repo.open(tmp_path / "a", vault=v)
    again.create({"type": "x@1", "text": "hi"})  # commits save keys (wseq): still sealed
    assert Repo.open(tmp_path / "a", vault=v).keys["writer"] == seed
    # a plaintext device is sealed the first time it is opened with a vault
    Repo.new(tmp_path / "b", ["https://b.example/"])
    assert (tmp_path / "b" / "keys.cbor").exists()
    Repo.open(tmp_path / "b", vault=v)
    assert not (tmp_path / "b" / "keys.cbor").exists() and Repo.keys_sealed(tmp_path / "b")


def files_text(base):
    return b"".join(p.read_bytes() for p in base.rglob("*") if p.is_file())


def test_client_keeps_no_plaintext_secrets(tmp_path):
    gh = FakeGitHub()
    c = Client(tmp_path / "lap", DirFetcher({}), gh, master=secrets.FileMaster(tmp_path / "lap"))
    a = c.create("Alice", LOC, [{"kind": "github", "repo": gh.repo, "token": "ghp_SECRET_TOKEN"}])["id"]
    c.post(a, "hello")
    c.flush()
    assert "token" not in json.loads((c.profile(a).base / "profile.json").read_text())["destinations"][0]
    disk = files_text(tmp_path / "lap")
    assert b"ghp_SECRET_TOKEN" not in disk and c.profile(a).repo.keys["writer"] not in disk
    assert c.security()["store"] == "file" and not c.security()["secure"]
    home = c.destinations(a)[0]
    c.update_destination(a, home["id"], {"token": "ghp_NEW"})
    assert c.profile(a).target(home).token == "ghp_NEW"


def test_legacy_plaintext_token_and_keys_migrate(tmp_path):
    gh = FakeGitHub()
    base = tmp_path / "old"
    Repo.new(base / "device", [LOC])  # a device from before the vault
    (base / "app.json").write_text(json.dumps(
        {"target": {"kind": "github", "repo": gh.repo, "token": "ghp_OLD"}, "ready": True}))
    c = Client(base, DirFetcher({}), gh, master=secrets.FileMaster(base))
    ov = c.overview()
    assert ov["state"] == "ready"
    p = c.profile(ov["active"])
    assert p.target(p.destinations()[0]).token == "ghp_OLD"  # opening migrated it
    assert b"ghp_OLD" not in files_text(base) and Repo.keys_sealed(p.dir)


def test_sealed_single_identity_secrets_migrate_after_unlock(tmp_path):
    """A browser device from the single-identity layout: keys and token
    sealed under the passphrase; adopted while locked, re-keyed on unlock."""
    from coulomb.vault import Vault

    gh = FakeGitHub()
    base = tmp_path / "web"
    master = secrets.PassphraseMaster(base, "correct horse")
    vault = Vault(master.create())
    Repo.new(base / "device", [LOC], vault=vault)
    (base / "secrets.sealed").write_bytes(vault.seal(json.dumps({"token": "ghp_V0"}).encode(),
                                                     b"coulomb-app/secrets"))
    (base / "app.json").write_text(json.dumps({"target": {"kind": "github", "repo": gh.repo}, "ready": True}))
    c = Client(base, DirFetcher({}), gh, master=None)
    assert c.overview()["state"] == "locked"
    c.unlock("correct horse")
    ov = c.overview()
    p = c.profile(ov["active"])
    assert p.target(p.destinations()[0]).token == "ghp_V0" and not (p.base / "secrets.v0").exists()
    assert ov["identities"][0]["identity"].startswith("c1i")


def test_browser_passphrase_lock(tmp_path):
    gh = FakeGitHub()
    base = tmp_path / "web"
    dest = [{"kind": "github", "repo": gh.repo, "token": "t"}]
    c = Client(base, DirFetcher({}), gh, master=None)  # what a browser gets
    assert c.overview()["needs_passphrase"]
    with pytest.raises(Locked):
        c.create("Alice", LOC, dest)
    with pytest.raises(secrets.SecretsError):
        c.set_passphrase("short")
    a = c.create("Alice", LOC, dest, passphrase="correct horse")["id"]
    b = c.create("Bob", "https://bob.example/", [], passphrase="ignored: already unlocked")["id"]
    c.post(a, "hi")
    assert not any(p.name == "master.key" for p in base.rglob("*"))  # only the wrapped key is stored
    # a new visit: locked until the passphrase is given; it unlocks every identity
    c2 = Client(base, DirFetcher({}), gh, master=None)
    assert c2.overview()["state"] == "locked" and c2.flush() == {}
    with pytest.raises(Locked):
        c2.create("Eve", LOC, [], passphrase="another passphrase")
    with pytest.raises(ValueError):
        c2.unlock("wrong horse")
    assert c2.overview()["state"] == "locked"
    c2.unlock("correct horse")
    assert c2.overview()["state"] == "ready" and [p.text for p in c2.timeline(a)] == ["hi"]
    assert c2.whoami(b)["name"] == "Bob"


def test_changing_the_passphrase(tmp_path):
    gh = FakeGitHub()
    base = tmp_path / "web"
    c = Client(base, DirFetcher({}), gh, master=None)
    a = c.create("Alice", LOC, [{"kind": "github", "repo": gh.repo, "token": "t"}], passphrase="correct horse")["id"]
    c.post(a, "hi")
    sealed = {f: f.read_bytes() for f in base.rglob("*.sealed")}
    with pytest.raises(ValueError, match="isn't right"):
        c.change_passphrase("wrong horse", "battery staple")
    with pytest.raises(ValueError, match="8 characters"):
        c.change_passphrase("correct horse", "short")
    c.change_passphrase("correct horse", "battery staple")
    assert {f: f.read_bytes() for f in base.rglob("*.sealed")} == sealed  # (only the wrapping changed)
    c.post(a, "still here")
    c2 = Client(base, DirFetcher({}), gh, master=None)
    with pytest.raises(ValueError):
        c2.unlock("correct horse")
    c2.unlock("battery staple")
    assert [p.text for p in c2.timeline(a)] == ["still here", "hi"]


def test_older_passphrase_layout_converts(tmp_path):
    """master.salt alone (the master key was the passphrase's derived key):
    still opens; a change wraps that same key."""
    import hashlib

    base = tmp_path / "web"
    base.mkdir()
    salt = os.urandom(16)
    (base / "master.salt").write_bytes(salt)
    old_key = hashlib.pbkdf2_hmac("sha256", b"correct horse", salt, secrets.PBKDF2_ITERATIONS, 32)
    Repo.new(base / "ids" / "x", [LOC], vault=Vault(old_key))  # (sealed under the old key)
    assert secrets.PassphraseMaster(base, "correct horse").load() == old_key
    c = Client(base, DirFetcher({}), None, master=None)
    c.unlock("correct horse")
    c.change_passphrase("correct horse", "battery staple")
    assert not (base / "master.salt").exists() and (base / "master.wrapped").exists()
    assert secrets.PassphraseMaster(base, "battery staple").load() == old_key
    with pytest.raises(secrets.SecretsError):
        secrets.PassphraseMaster(base, "correct horse").load()


def test_keyring_master(tmp_path, monkeypatch):
    keyring = pytest.importorskip("keyring")
    from keyring.backend import KeyringBackend

    class Memory(KeyringBackend):
        priority = 1

        def __init__(self):
            super().__init__()
            self.store = {}

        def get_password(self, s, a):
            return self.store.get((s, a))

        def set_password(self, s, a, p):
            self.store[(s, a)] = p

        def delete_password(self, s, a):
            self.store.pop((s, a), None)

    monkeypatch.delenv("COULOMB_MASTER", raising=False)
    previous = keyring.get_keyring()
    keyring.set_keyring(Memory())
    try:
        _check_keyring(tmp_path)
    finally:
        keyring.set_keyring(previous)


def _check_keyring(tmp_path):
    assert secrets.KeyringMaster.usable()
    assert isinstance(secrets.platform_master(tmp_path), secrets.KeyringMaster)
    m = secrets.KeyringMaster(tmp_path)
    assert m.load() is None
    k = m.create()
    assert secrets.KeyringMaster(tmp_path).load() == k and len(k) == 32
    assert secrets.KeyringMaster(tmp_path / "other").load() is None  # one entry per device directory


class _PresenceMaster(secrets.FileMaster):
    """A private-tier master that, like Android's, works only while the user is there."""

    def __init__(self, base):
        super().__init__(base)
        self.path = base / "private.key"
        self.present = True

    def load(self):
        if not self.present:
            raise secrets.SecretsLocked("unlock first")
        return super().load()


def test_messages_lock_apart_from_the_rest(tmp_path):
    """The private tier (C.K.4) under its own master: open while the app is
    in use, closed once it's been away a while (posting and syncing go on),
    opened again with the user."""
    gh = FakeGitHub()
    base = tmp_path / "phone"
    private = _PresenceMaster(base)
    c = Client(base, DirFetcher({}), gh, master=secrets.FileMaster(base), private_master=private)
    a = c.create("Alice", LOC, [{"kind": "github", "repo": gh.repo, "token": "ghp_x"}])["id"]
    assert c.private_state() == "open" and c.chats(a) == []
    p = c.profile(a)
    assert (p.repo.private_dir / "keys.sealed").exists() and (p.repo.private_dir / ".no-backup").exists()

    assert c.security()["lock_minutes"] == 30
    c.app_hidden()
    c.sync(a)  # (a background sync, away less than the setting: still open)
    assert c.private_state() == "open"
    with pytest.raises(ValueError):
        c.set_private_lock(7)
    c.set_private_lock(1)
    assert Client(base, DirFetcher({}), gh, master=secrets.FileMaster(base)).private_lock_after == 60  # (kept)
    c._hidden_at -= 61
    private.present = False
    c.sync(a)  # (away longer)
    assert c.private_state() == "locked" and not p.repo.private_unlocked and "box" not in p.repo.keys
    c.post(a, "still posting")
    with pytest.raises(RepoError):
        c.chats(a)
    with pytest.raises(Locked):
        c.unlock_private()
    private.present = True
    c.unlock_private()
    assert c.private_state() == "open" and c.chats(a) == []

    # opened again from disk while the user's away: the same
    private.present = False
    c2 = Client(base, DirFetcher({}), gh, master=secrets.FileMaster(base), private_master=private)
    assert c2.private_state() == "locked" and not c2.profile(a).repo.private_unlocked
