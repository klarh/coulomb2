"""Copies of the app with no server (design C.L.8) on GitHub Pages, and updating them from where
they came from. A copy is its folder's files (`static_build.files`), the same in every folder,
and version.json lists them (index.html and 404.html aside), with their version (their hash),
when it was made (`built`: of two copies, the later is the newer), where the copy is updated from
(`source`) and, once updated, its repository and branch.

On GitHub Pages a copy is in its site's repository, in app/ (`static_build.in_repo`): the site at
https://you.github.io/NAME/, the app at .../NAME/app/. It starts as a zip (`static_build --zip`:
a release's, or a server's /static-app/) whose files someone uploads to the root of a repository
of their own (GitHub's uploader takes no folders) and serves with Pages (README.md: the guide);
at Start, before the site is first published there, it moves itself into app/ (`update`,
`from_root`). Updating it (Settings -> Publishing -> This app)
writes the newer files there with the token they gave the app for their site (Contents):

    shared, src = fetch_app(mine["source"], get)         # (a copy's own files, checked)
    GitHub(token).update("you/site", shared, source=src)  # its default branch, unless named

`--deploy` (static_build) puts one in a repository directly, made if need be, Pages turned on.
"""

from __future__ import annotations

import json
import re
import time

from coulomb.transport import GitHubTarget, HttpError, http_request

from .static_build import FOLDER, MANIFEST, in_repo, manifest, pages, version_of

MOST = 64 * 1024 * 1024  # (a copy's files, all told)


class DeployError(ValueError):
    pass


def fetch_app(url: str, get=None, progress=None) -> tuple[dict[str, bytes], str]:
    """A copy's files that are the same in every folder (checked against its version), and
    where copies of it are updated from: its own `source`, else the copy itself. `get(url) ->
    bytes | None`; `progress(done, total)`."""
    get = get or _get
    url = url if url.endswith("/") else url + "/"
    raw = get(f"{url}{MANIFEST}?t={time.time_ns()}")
    try:
        m = json.loads(raw or b"")
        names = [n for n in m["files"] if isinstance(n, str) and "/" not in n and n not in (MANIFEST, *pages())]
    except (ValueError, KeyError, TypeError):
        raise DeployError(f"no copy of the app at {url}") from None
    shared, total = {}, 0
    for i, n in enumerate(names):
        if progress is not None:
            progress(i, len(names))
        # (.nojekyll: empty, whatever's there -- GitHub's uploader leaves out hidden files, and its
        # editor won't make an empty one)
        # (asked for as of this version: a browser's cache can't answer with an older file)
        data = b"" if n == ".nojekyll" else get(f"{url}{n}?v={m.get('version', '')}")
        if data is None:
            raise DeployError(f"{url}{n} isn't there")
        total += len(data)
        if total > MOST:
            raise DeployError("that copy is too big")
        shared[n] = data
    if version_of(shared) != m.get("version"):
        raise DeployError(f"the copy at {url} doesn't match its version.json (being updated? try again)")
    return shared, m.get("source") or url


def manifest_of(raw: bytes | None) -> dict:
    try:
        m = json.loads(raw or b"")
        return m if isinstance(m, dict) else {}
    except ValueError:
        return {}


def site_of(here: str | None) -> str | None:
    """The site a copy's address (in its repository's app/) is beside."""
    return here[: -len(FOLDER) - 1] if here and here.endswith(f"/{FOLDER}/") else None


def at_root(here: str | None) -> str | None:
    """A copy at a github.io site's own address (uploaded there, not moved into app/ yet): it."""
    return here if here and site_of(here) is None and repo_of(here) else None


def repo_of(url: str | None) -> str | None:
    """The repository a github.io site address is served from (owner/name, or the owner's own
    owner/owner.github.io); None for any other address."""
    m = re.fullmatch(r"https://([A-Za-z0-9-]+)\.github\.io/(?:([A-Za-z0-9._-]+)/)?", url or "")
    if m is None:
        return None
    return f"{m[1]}/{m[2]}" if m[2] else f"{m[1]}/{m[1].lower()}.github.io"


def _get(url: str) -> bytes | None:
    status, data = http_request("GET", url, {}, timeout=60)
    return data if status == 200 else None


class GitHub:
    """An account's repositories, through the REST API (as `GitHubTarget`: no git, so from a
    browser too). `request(method, path, body) -> (status, json | bytes)` is injectable."""

    API = "https://api.github.com"

    def __init__(self, token: str, request=None, api: str | None = None):
        if not token:
            raise DeployError("a GitHub token")
        self.token, self.api = token, (api or self.API).rstrip("/")
        self._request = request or GitHubTarget("-/-", token=token, api=self.api)._http
        self._login: str | None = None

    def _call(self, method: str, path: str, body=None, ok=(200, 201)):
        status, out = self._request(method, path, body)
        if status not in ok:
            msg = out.get("message") if isinstance(out, dict) else ""
            raise HttpError(f"GitHub {method} {path}: HTTP {status} {msg or ''}".strip(), status)
        return status, out

    def login(self) -> str:
        if self._login is None:
            self._login = self._call("GET", "/user")[1]["login"]
        return self._login

    @staticmethod
    def base(repo: str) -> str:
        """The folder a repository's Pages are served at."""
        owner, name = repo.split("/", 1)
        return "/" if name.lower() == f"{owner.lower()}.github.io" else f"/{name}/"

    def address(self, repo: str) -> str:
        """The site's address (the app's: its app/)."""
        return f"https://{repo.split('/', 1)[0].lower()}.github.io{self.base(repo)}"

    def default_branch(self, repo: str) -> str:
        """The repository's default branch (what a repository made on GitHub serves: main)."""
        status, out = self._call("GET", f"/repos/{repo}", ok=(200, 403, 404))
        if status != 200:
            raise DeployError(f"this token can't see {repo}: give it that repository too")
        return out.get("default_branch") or "main"

    def ensure_repo(self, repo: str, about: str = "") -> bool:
        """Make the repository if there's none (public, with a first commit: the API can't add to
        an empty one). Whether it was made."""
        status, _ = self._call("GET", f"/repos/{repo}", ok=(200, 404))
        if status == 200:
            return False
        owner, name = repo.split("/", 1)
        path = "/user/repos" if owner.lower() == self.login().lower() else f"/orgs/{owner}/repos"
        self._call("POST", path, {"name": name, "description": about, "auto_init": True,
                                  "has_issues": False, "has_wiki": False})
        return True

    def ensure_pages(self, repo: str, branch: str) -> str:
        """Pages on, from `branch`, if they aren't on at all (on already: left as they are; a token
        that can't see Pages settings: taken as on, as the guide has them). The address they're
        served at."""
        status, out = self._call("GET", f"/repos/{repo}/pages", ok=(200, 403, 404))
        if status == 404:
            status, out = self._call("POST", f"/repos/{repo}/pages", {"source": {"branch": branch, "path": "/"}},
                                     ok=(201, 403, 404, 409, 422))
            if status in (403, 404, 422):
                raise DeployError(f"turn GitHub Pages on for {repo} (its Settings → Pages: from {branch})")
        url = out.get("html_url") if isinstance(out, dict) else None
        return url if isinstance(url, str) and url.startswith("https://") else self.address(repo)

    def update(self, repo: str, shared: dict[str, bytes], source: str | None = None,
               branch: str | None = None, make: bool = False, from_root: bool = False,
               keep: dict[str, bytes] | None = None, built: int | None = None) -> str:
        """Write a copy's files (`shared`, and its two pages) to the site's repository's app/ (and
        its 404 page at the root), on `branch` (default: the repository's default), in one commit,
        with what the copy before had and this one doesn't (an older bundle) taken out; the site's
        own files are left as they are. `make`: the repository and its Pages too, if need be.
        `from_root`: the copy uploaded to the repository's root moves (its files there taken out
        but the 404 page; the site's then put there). `keep`: the site's own files at those paths
        (uploaded over: put back). `built`: when the copy was made (its version.json's). The app's
        address."""
        if make:
            self.ensure_repo(repo, "My site, and Coulomb")
        branch = branch or self.default_branch(repo)
        files = in_repo({**shared, **pages()})
        m = {**manifest_of(manifest(shared, source, **({"built": built} if isinstance(built, int) else {}))),
             "repo": repo, "branch": branch}
        t = GitHubTarget(repo, branch, self.token, request=self._request, api=self.api,
                         message="coulomb app " + m["version"])
        old = manifest_of(t.read(f"{FOLDER}/{MANIFEST}"))
        for n in old.get("files") or []:
            if isinstance(n, str) and "/" not in n and f"{FOLDER}/{n}" not in files:
                t.delete(f"{FOLDER}/{n}")
        if from_root:
            root = manifest_of(t.read(MANIFEST))
            if not root.get("version"):
                raise DeployError(f"no copy of the app at the root of {repo}")
            for n in [*(root.get("files") or []), MANIFEST, "index.html"]:
                if isinstance(n, str) and "/" not in n and n not in files:
                    if keep and n in keep:
                        t.put(n, keep[n])
                    else:
                        t.delete(n)
        for n, data in files.items():
            t.put(n, data)
        t.put(f"{FOLDER}/{MANIFEST}", json.dumps(m, indent=1).encode())
        t.finish()
        site = self.ensure_pages(repo, branch) if make else self.address(repo)
        return site.rstrip("/") + f"/{FOLDER}/"


def guide(here: str, zip_url: str | None = None) -> str:
    """How to set the app up on GitHub Pages (README.md says the same): the page beside a copy's
    files that copies are updated from (`here`), a server's /static-app/ or a release's Pages.
    `zip_url`: where the zip is (default: here)."""
    from html import escape

    zip_url = escape(zip_url or here + "coulomb-app.zip", quote=True)
    here = escape(here, quote=True)
    return ("<!doctype html><html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>Coulomb on GitHub Pages</title><link rel=stylesheet href='{here}style.css'></head><body>"
            "<main><h1>Your own Coulomb, on GitHub Pages</h1><ol>"
            f"<li><a href='{zip_url}'>Download the app</a> and unzip it.</li>"
            "<li>On GitHub, make a public repository with a README: its name is your site's address, "
            "https://<i>you</i>.github.io/<i>name</i>/ (or name it <i>you</i>.github.io: "
            "https://<i>you</i>.github.io/).</li>"
            "<li><i>Add file → Upload files</i>: drop in the files you unzipped (not the zip). Commit.</li>"
            "<li>Its <i>Settings → Pages</i>: deploy from a branch, <b>main</b>, root. Save.</li>"
            "<li><i>Settings → Developer settings → Fine-grained tokens</i>: a token for only that "
            "repository, with <b>Contents: read and write</b>.</li>"
            "<li>In a minute or two, open your site's address and choose Start: your name, that token, a "
            "passphrase. The app moves to <b>app/</b> there, and your site takes its place.</li></ol>"
            f"<p>Updates come from {here}: in the app, <i>Settings → Publishing → This app</i>.</p>"
            "</main></body></html>")
