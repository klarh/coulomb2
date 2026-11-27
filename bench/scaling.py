"""Per-change cost vs repository size: the work of adding one post to an
account with N posts (fold + build + render + publish), for growing N.

Every column should stay flat as N grows (O(change), not O(repo)).
Run:  python -m bench.scaling [--quick]"""

import statistics
import sys
import tempfile
import time
from pathlib import Path

from coulomb.transport import DirFetcher, DirTarget
from microblog.app import App
from tests.conftest import Clock
from coulomb.repo import Repo

QUICK = "--quick" in sys.argv
SIZES = [200, 1000] if QUICK else [200, 1000, 4000]
TRIALS = 20 if QUICK else 40


class CountingFiles:
    """Wraps the device's file store to count node reads and file writes."""

    def __init__(self, inner):
        self.inner, self.node_reads, self.writes = inner, 0, 0

    def __getattr__(self, k):
        return getattr(self.inner, k)

    def get(self, path):
        if "/n/" in path:
            self.node_reads += 1
        return self.inner.get(path)

    def put(self, path, data):
        changed = self.inner.put(path, data)
        self.writes += changed
        return changed


def run(n: int, tmp: Path) -> dict:
    clock = Clock()
    repo, _ = Repo.new(tmp / "dev", ["https://me.example/"], clock=clock)
    repo.store.files = files = CountingFiles(repo.store.files)
    target = DirTarget(tmp / "site")
    app = App(repo, DirFetcher({}))
    app.set_profile("Me")
    for i in range(n):
        app.post(f"post {i} #t{i % 9}")
    app.build()
    app.publish(target)
    rows = []
    for i in range(TRIALS):
        files.node_reads = files.writes = 0
        t = time.perf_counter()
        app.post(f"new {i} #t{i % 9}")
        app.build()
        out = app.publish(target)
        rows.append({
            "ms": (time.perf_counter() - t) * 1000,
            "memos": len(app.engine.recomputed),
            "visited": app.engine.visited,
            "node_reads": files.node_reads,
            "files_written": files.writes,
            "published": len(out["written"]) + len(out["deleted"]),
        })
    return {k: (statistics.median(r[k] for r in rows), max(r[k] for r in rows)) for k in rows[0]}


def main():
    print(f"{TRIALS} new posts on top of N existing; median / max per post\n")
    cols = ["ms", "memos", "visited", "node_reads", "files_written", "published"]
    print(f"{'N':>6} " + " ".join(f"{c:>16}" for c in cols))
    for n in SIZES:
        with tempfile.TemporaryDirectory() as d:
            r = run(n, Path(d))
        print(f"{n:>6} " + " ".join(f"{r[c][0]:>8.0f} /{r[c][1]:>6.0f}" for c in cols))


if __name__ == "__main__":
    main()
