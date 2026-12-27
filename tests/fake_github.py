"""An in-memory stand-in for the slice of the GitHub REST API GitHubTarget
uses (refs, commits, trees, blobs, raw contents). Trees are flat
{path: blob sha}; fast-forward checks follow parent links like the real API."""

import base64
import hashlib
import re
import urllib.parse


def _as_github_text(data: bytes) -> bytes:
    """What GitHub's contents API gives of a file: one it takes for text (mostly ASCII) decoded
    as Windows-1252 and sent as UTF-8; binary ones as they are."""
    if not data or sum(b < 0x80 for b in data) / len(data) < 0.7:
        return data
    try:
        data.decode("utf-8")
        return data
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace").encode("utf-8")


class FakeGitHub:
    def __init__(self, repo="alice/site"):
        self.repo = repo
        self.blobs: dict[str, bytes] = {}
        self.trees: dict[str, dict[str, str]] = {}
        self.commits: dict[str, dict] = {}
        self.refs: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []
        self.before_ref_update = None  # hook(branch): simulate another device pushing in between
        self.pages: dict | None = None  # (GitHub Pages: on, from {"branch", "path"})
        self.pages_forbidden = False  # (a token with Contents only: Pages settings are 403)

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
        if method == "GET" and path == "":
            return 200, {"full_name": self.repo, "default_branch": "main" if "main" in self.refs else "gh-pages"}
        if path == "/pages" and self.pages_forbidden:
            return 403, {"message": "Resource not accessible by personal access token"}
        if path == "/pages":
            if method == "GET":
                return (200, self._pages_out()) if self.pages else (404, {"message": "Not Found"})
            if self.pages:
                return 409, {"message": "GitHub Pages is already enabled."}
            if body["source"]["branch"] not in self.refs:
                return 422, {"message": "The branch doesn't exist"}
            self.pages = body["source"]
            return 201, self._pages_out()
        if method == "GET" and (m := re.fullmatch(r"/git/ref/heads/([^?]+)(?:\?.*)?", path)):
            sha = self.refs.get(m[1])
            return (200, {"object": {"sha": sha}}) if sha else (404, {"message": "Not Found"})
        if method == "GET" and (m := re.fullmatch(r"/contents/(.+)\?ref=(\w+)", path)):
            tree = self.trees[self.commits[m[2]]["tree"]]
            s = tree.get(urllib.parse.unquote(m[1]))
            if not s:
                return 404, ({"message": "Not Found"} if not raw else b"")
            # (as GitHub: a file it takes for text comes back re-encoded, raw or in base64 -- read
            # the blob for its bytes)
            text = _as_github_text(self.blobs[s])
            return (200, text) if raw else (200, {"type": "file", "sha": s,
                                                  "content": base64.b64encode(text).decode()})
        if method == "GET" and (m := re.fullmatch(r"/git/blobs/(\w+)", path)):
            data = self.blobs.get(m[1])
            if data is None:
                return 404, {"message": "Not Found"}
            return (200, data) if raw else (200, {"sha": m[1], "content": base64.b64encode(data).decode()})
        if method == "GET" and (m := re.fullmatch(r"/git/trees/(\w+)", path)):
            return 200, {"sha": m[1], "tree": [{"path": p, "sha": s} for p, s in self.trees[m[1]].items()]}
        if method == "DELETE" and (m := re.fullmatch(r"/git/refs/heads/(.+)", path)):
            return (204, b"") if self.refs.pop(m[1], None) else (422, {"message": "Reference does not exist"})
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

    def _pages_out(self) -> dict:
        owner, name = self.repo.split("/")
        path = "/" if name == f"{owner}.github.io" else f"/{name}/"
        return {"html_url": f"https://{owner}.github.io{path}", "source": self.pages}

    def init(self, branch="main"):
        """A first commit (as a repository made with auto_init has)."""
        self.trees["t0"] = {}
        self.blobs[self._sha("blob", b"# readme")] = b"# readme"
        self.commits["c0"] = {"tree": "t0", "parents": []}
        self.refs[branch] = "c0"
        self.push_file(branch, "README.md", b"# readme")


class FakeGitHubAccount:
    """One account's repositories (each a FakeGitHub): /user, making repositories, and what
    each one is asked, routed to it."""

    def __init__(self, login="alice"):
        self.login, self.repos = login, {}
        self.calls: list[tuple[str, str]] = []

    def __call__(self, method, path, body=None):
        self.calls.append((method, path))
        bare = path.removeprefix("raw:")
        if bare == "/user":
            return 200, {"login": self.login}
        if method == "POST" and bare == "/user/repos":
            full = f"{self.login}/{body['name']}"
            if full in self.repos:
                return 422, {"message": "name already exists on this account"}
            self.repos[full] = FakeGitHub(full)
            if body.get("auto_init"):
                self.repos[full].init()
            return 201, {"full_name": full}
        m = re.match(r"/repos/([^/]+/[^/?]+)", bare)
        if m is None or m[1] not in self.repos:
            return 404, {"message": "Not Found"}
        return self.repos[m[1]](method, path, body)
