"""Secrets at rest: the vault, sealed repo keys, and the app's master-key
providers and passphrase lock."""

import json
import os

import pytest

from coulomb.repo import Repo, RepoError
from coulomb.transport import DirFetcher
from coulomb.vault import Vault, VaultError
from coulomb_app import secrets
from coulomb_app.controller import Controller, Locked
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


def test_controller_keeps_no_plaintext_secrets(tmp_path):
    gh = FakeGitHub()
    c = Controller(tmp_path / "lap", DirFetcher({}), gh, master=secrets.FileMaster(tmp_path / "lap"))
    c.create("Alice", LOC, {"kind": "github", "repo": gh.repo, "token": "ghp_SECRET_TOKEN"})
    c.post("hello")
    assert "token" not in json.loads((tmp_path / "lap" / "app.json").read_text())["target"]
    disk = files_text(tmp_path / "lap")
    assert b"ghp_SECRET_TOKEN" not in disk and c.repo.keys["writer"] not in disk
    assert c.security() == {"store": "file", "secure": False}
    c.set_token("ghp_NEW")
    assert c.target().token == "ghp_NEW"


def test_legacy_plaintext_token_and_keys_migrate(tmp_path):
    gh = FakeGitHub()
    base = tmp_path / "old"
    Repo.new(base / "device", [LOC])  # a device from before the vault
    (base / "app.json").write_text(json.dumps(
        {"target": {"kind": "github", "repo": gh.repo, "token": "ghp_OLD"}, "ready": True}))
    c = Controller(base, DirFetcher({}), gh, master=secrets.FileMaster(base))
    assert c.state() == "ready"
    assert c.target().token == "ghp_OLD"  # opening migrated it
    assert b"ghp_OLD" not in files_text(base) and Repo.keys_sealed(base / "device")


def test_browser_passphrase_lock(tmp_path):
    gh = FakeGitHub()
    base = tmp_path / "web"
    c = Controller(base, DirFetcher({}), gh, master=None)  # what a browser gets
    with pytest.raises(Locked):
        c.create("Alice", LOC, {"kind": "github", "repo": gh.repo, "token": "t"})
    with pytest.raises(secrets.SecretsError):
        c.set_passphrase("short")
    c.create("Alice", LOC, {"kind": "github", "repo": gh.repo, "token": "t"}, passphrase="correct horse")
    c.post("hi")
    assert not any(p.name == "master.key" for p in base.rglob("*"))  # only a salt is stored
    # a new visit: locked until the passphrase is given
    c2 = Controller(base, DirFetcher({}), gh, master=None)
    assert c2.state() == "locked"
    with pytest.raises(ValueError):
        c2.unlock("wrong horse")
    assert c2.state() == "locked"
    c2.unlock("correct horse")
    assert c2.state() == "ready" and [p.text for p in c2.timeline()] == ["hi"]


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
