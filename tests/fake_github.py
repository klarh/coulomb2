"""An in-memory stand-in for the slice of the GitHub REST API GitHubTarget
uses (refs, commits, trees, blobs, raw contents). Trees are flat
{path: blob sha}; fast-forward checks follow parent links like the real API."""

import base64
import hashlib
import re
import urllib.parse


class FakeGitHub:
    def __init__(self, repo="alice/site"):
        self.repo = repo
        self.blobs: dict[str, bytes] = {}
        self.trees: dict[str, dict[str, str]] = {}
        self.commits: dict[str, dict] = {}
        self.refs: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []
        self.before_ref_update = None  # hook(branch): simulate another device pushing in between

    def _sha(self, kind, data: bytes) -> str:
        return hashlib.sha1(kind.encode() + b"\0" + data).hexdigest()

    def files(self, branch="gh-pages") -> dict[str, bytes]:
        if branch not in self.refs:
            return {}
        tree = self.trees[self.commits[self.refs[branch]]["tree"]]
        return {p: self.blobs[s] for p, s in tree.items()}

    def _ancestor(self, a, b) -> bool:
        todo = [b]
        while todo:
            c = todo.pop()
            if c == a:
                return True
            todo += self.commits[c]["parents"]
        return False

    def push_file(self, branch, path, data: bytes):
        """Another client commits one file (moves the branch)."""
        sha = self._sha("blob", data)
        self.blobs[sha] = data
        tip = self.refs[branch]
        tree = dict(self.trees[self.commits[tip]["tree"]], **{path: sha})
        t = self._sha("tree", repr(sorted(tree.items())).encode())
        self.trees[t] = tree
        c = self._sha("commit", f"{t}{tip}{len(self.commits)}".encode())
        self.commits[c] = {"tree": t, "parents": [tip]}
        self.refs[branch] = c

    def __call__(self, method, path, body=None):
        self.calls.append((method, path))
        raw = path.startswith("raw:")
        path = path[4:] if raw else path
        pre = f"/repos/{self.repo}"
        assert path.startswith(pre), path
        path = path[len(pre):]
        if method == "GET" and (m := re.fullmatch(r"/git/ref/heads/(.+)", path)):
            sha = self.refs.get(m[1])
            return (200, {"object": {"sha": sha}}) if sha else (404, {"message": "Not Found"})
        if method == "GET" and (m := re.fullmatch(r"/contents/(.+)\?ref=(\w+)", path)):
            assert raw
            tree = self.trees[self.commits[m[2]]["tree"]]
            s = tree.get(urllib.parse.unquote(m[1]))
            return (200, self.blobs[s]) if s else (404, b"")
        if method == "GET" and (m := re.fullmatch(r"/git/commits/(\w+)", path)):
            return 200, {"sha": m[1], "tree": {"sha": self.commits[m[1]]["tree"]}}
        if method == "POST" and path == "/git/blobs":
            data = base64.b64decode(body["content"])
            sha = self._sha("blob", data)
            self.blobs[sha] = data
            return 201, {"sha": sha}
        if method == "POST" and path == "/git/trees":
            tree = dict(self.trees[body["base_tree"]]) if "base_tree" in body else {}
            for e in body["tree"]:
                if "content" in e:
                    data = e["content"].encode()
                    s = self._sha("blob", data)
                    self.blobs[s] = data
                    tree[e["path"]] = s
                elif e["sha"] is None:
                    tree.pop(e["path"], None)
                else:
                    tree[e["path"]] = e["sha"]
            t = self._sha("tree", repr(sorted(tree.items())).encode())
            self.trees[t] = tree
            return 201, {"sha": t}
        if method == "POST" and path == "/git/commits":
            c = self._sha("commit", f"{body['tree']}{body['parents']}{len(self.commits)}".encode())
            self.commits[c] = {"tree": body["tree"], "parents": list(body["parents"])}
            return 201, {"sha": c}
        if method == "POST" and path == "/git/refs":
            b = body["ref"].removeprefix("refs/heads/")
            if b in self.refs:
                return 422, {"message": "Reference already exists"}
            self.refs[b] = body["sha"]
            return 201, {}
        if method == "PATCH" and (m := re.fullmatch(r"/git/refs/heads/(.+)", path)):
            if self.before_ref_update:
                hook, self.before_ref_update = self.before_ref_update, None
                hook(m[1])
            if not body.get("force") and not self._ancestor(self.refs[m[1]], body["sha"]):
                return 422, {"message": "Update is not a fast forward"}
            self.refs[m[1]] = body["sha"]
            return 200, {}
        raise AssertionError(f"unexpected {method} {path}")
