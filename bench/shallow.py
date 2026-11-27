"""What a new device fetches before it can write, by how it starts.

    python -m bench.shallow

For an identity with N posts (built, packed and published), a new device:
  * replay  -- joins and replays every writer's history (`pull`);
  * shallow -- bootstraps from the signed checkpoint, holding the newest ~20 posts;
  * full    -- bootstraps a builder from the checkpoint (whole current state);
then the shallow device edits the *oldest* post (one verified point lookup).
"""

import tempfile
from pathlib import Path

from coulomb.ids import ckey
from coulomb.index import time_prefix
from coulomb.repo import Repo
from coulomb.sync import Selection
from tests.conftest import World

POST = "coulomb.microblog.post@1"


class Counting:
    def __init__(self, inner):
        self.inner, self.n, self.bytes = inner, 0, 0

    def get(self, url, mutable=False):
        data = self.inner.get(url, mutable)
        self.n += 1
        self.bytes += len(data or b"")
        return data


def run(n: int) -> dict:
    w = World(Path(tempfile.mkdtemp()))
    alice = w.identity("alice")
    posts = [alice.create({"type": POST, "text": f"post number {i} " + "x" * 80}) for i in range(n)]
    w.build_publish(alice, "alice")
    out = {}

    def new_device(name):
        d = Repo.join(w.tmp / "devices" / name, alice.iid, alice.envelope_bytes, name, clock=w.clock)
        alice.grant_writer(d.writer_request())
        w.publish(alice, "alice")
        d.refresh_identity(w.fetcher)
        return d

    f = Counting(w.fetcher)
    new_device("replay").pull(f)
    out["replay"] = (f.n, f.bytes)
    f = Counting(w.fetcher)
    phone = new_device("phone")
    phone.bootstrap(f, selections=[Selection("time", time_prefix(POST), start=ckey(POST, w.clock.t - 2 * 20))])
    out["shallow"] = (f.n, f.bytes)
    f.n = f.bytes = 0
    phone.fetcher = f
    phone.edit(posts[0], {"type": POST, "text": "edited"})
    out["edit oldest"] = (f.n, f.bytes)
    f = Counting(w.fetcher)
    new_device("ci").bootstrap(f, full=True)
    out["full"] = (f.n, f.bytes)
    return out


def main():
    print("requests / KB fetched before a new device can write\n")
    print(f"{'N':>6} {'replay history':>18} {'shallow (+20 newest)':>22} {'then edit oldest':>18} {'full (builder)':>16}")
    for n in (500, 2000):
        r = run(n)
        cells = [f"{r[k][0]} / {r[k][1] // 1024}" for k in ("replay", "shallow", "edit oldest", "full")]
        print(f"{n:>6} {cells[0]:>18} {cells[1]:>22} {cells[2]:>18} {cells[3]:>16}")


if __name__ == "__main__":
    main()
