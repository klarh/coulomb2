import os

import pytest

# tests never touch the real OS keyring: the app's master key goes to a file
os.environ["COULOMB_MASTER"] = "file"
# the command line seals device keys under a passphrase (cheap key derivation in tests)
os.environ["COULOMB_PASSPHRASE"] = "test passphrase"
import coulomb.vault

coulomb.vault.KDF_ITERATIONS = 1000

from coulomb.repo import Repo
from coulomb.transport import DirFetcher, DirTarget

POST = "coulomb.microblog.post@1"


@pytest.fixture(autouse=True)
def _polite_fresh():
    """What one test's fetches learned about hosts (transport.POLITE) isn't the next one's."""
    from coulomb.transport import POLITE

    POLITE.clear()
    yield
    POLITE.clear()


class Clock:
    def __init__(self, t=1_700_000_000_000):
        self.t = t

    def __call__(self):
        self.t += 1
        return self.t


class World:
    """A few identities, each publishing to its own directory 'host'."""

    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.clock = Clock()
        self.hosts = {}
        self.fetcher = DirFetcher({})

    def url(self, name):
        return f"https://{name}.example/"

    def host(self, name):
        if name not in self.hosts:
            d = self.tmp / "hosts" / name
            d.mkdir(parents=True)
            self.hosts[name] = DirTarget(d)
            self.fetcher.mapping[self.url(name)] = d
        return self.hosts[name]

    def identity(self, name, **kw):
        self.host(name)
        repo, rec = Repo.new(self.tmp / "devices" / name, [self.url(name)], clock=self.clock, **kw)
        repo.recovery = rec
        return repo

    def publish(self, repo, name, **kw):
        return repo.publish(self.host(name), **kw)

    def build_publish(self, repo, name):
        r = repo.build()
        self.publish(repo, name)
        return r

    def publish_app(self, app, name):
        """An app (microblog) builds its site and publishes it to `name`'s host."""
        app.build()
        return app.publish(self.host(name))

    def rounds(self, apps: dict, n: int = 2):
        """Everyone publishes, then everyone syncs (`n` times: answers to what arrived go out too)."""
        for _ in range(n):
            for name, a in apps.items():
                self.publish_app(a, name)
            for a in apps.values():
                a.sync()


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)
