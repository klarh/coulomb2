"""Copies of the app with no server (design C.L.8) on GitHub Pages: installing one (a
repository of its own, made if need be, with Pages on) and updating it from where it came
from. A copy is its folder's files (`static_build.files`): all but index.html and 404.html are
the same in every folder, and version.json lists them, with their version (their hash),
where the copy is updated from (`source`) and the repository it's in.

    gh = GitHub(token)
    shared, src = fetch_app("https://someone.github.io/app/", get)   # (a copy's own files)
    gh.install(shared, source=src)              # you/app, Pages on, and you/you.github.io for the site
    gh.update("you/app", shared, source=src)    # a newer version, the folder's two pages kept as they were

The token is the account's: classic with public_repo (or repo), or fine-grained with
Administration, Contents and Pages (read and write) on the repositories.
"""

from __future__ import annotations

import json

from coulomb.transport import GitHubTarget, HttpError, http_request

from .static_build import MANIFEST, pages, version_of

BRANCH = "gh-pages"
MOST = 64 * 1024 * 1024  # (a copy's files, all told)


class DeployError(ValueError):
    pass


def fetch_app(url: str, get=None) -> tuple[dict[str, bytes], str]:
    """A copy's files that are the same in every folder (checked against its version), and
    where copies of it are updated from: its own `source`, else the copy itself. `get(url) ->
    bytes | None`."""
    get = get or _get
    url = url if url.endswith("/") else url + "/"
    raw = get(url + MANIFEST)
    try:
        m = json.loads(raw or b"")
        names = [n for n in m["files"] if isinstance(n, str) and "/" not in n and n not in (MANIFEST, *pages("/"))]
    except (ValueError, KeyError, TypeError):
        raise DeployError(f"no copy of the app at {url}") from None
    shared, total = {}, 0
    for n in names:
        data = get(url + n)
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
        self._http = GitHubTarget("-/-", token=token, api=self.api)._http
        self._request = request or self._http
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

    def site_repo(self) -> str:
        """The account's own site's repository (served at https://<login>.github.io/)."""
        return f"{self.login()}/{self.login().lower()}.github.io"

    def base(self, repo: str) -> str:
        """The folder a repository's Pages are served at."""
        owner, name = repo.split("/", 1)
        return "/" if name.lower() == f"{owner.lower()}.github.io" else f"/{name}/"

    def address(self, repo: str) -> str:
        owner = repo.split("/", 1)[0].lower()
        return f"https://{owner}.github.io{self.base(repo)}"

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

    def ensure_pages(self, repo: str, branch: str = BRANCH) -> str:
        """Pages on, from `branch`, if they aren't on at all (on already: left as they are).
        The address they're served at."""
        status, out = self._call("GET", f"/repos/{repo}/pages", ok=(200, 404))
        if status == 404:
            status, out = self._call("POST", f"/repos/{repo}/pages", {"source": {"branch": branch, "path": "/"}},
                                     ok=(201, 409))
        url = out.get("html_url") if isinstance(out, dict) else None
        return url if isinstance(url, str) and url.startswith("https://") else self.address(repo)

    def put_app(self, repo: str, files: dict[str, bytes], branch: str = BRANCH) -> str:
        """Write a copy's files to the repository's `branch` (made if need be), in one commit,
        with what the copy before had and this one doesn't (an older bundle) taken out; Pages
        on. Its address."""
        self.ensure_repo(repo, "Coulomb, in the browser")
        t = GitHubTarget(repo, branch, self.token, request=self._request, api=self.api,
                         message="coulomb app " + manifest_of(files.get(MANIFEST)).get("version", ""))
        old = manifest_of(t.read(MANIFEST))
        m = {**manifest_of(files.get(MANIFEST)), "repo": repo, "branch": branch}
        for n in old.get("files") or []:
            if isinstance(n, str) and "/" not in n and n not in files:
                t.delete(n)
        for n, data in files.items():
            t.put(n, data)
        t.put(MANIFEST, json.dumps(m, indent=1).encode())
        t.finish()
        return self.ensure_pages(repo, branch)

    def install(self, shared: dict[str, bytes], name: str = "app", source: str | None = None) -> dict:
        """A copy of the app in the account's repository `name`, and the repository its site
        goes to (made if need be; Pages turned on there once the site's first published:
        `ensure_pages`). {"app", "repo", "site_repo", "site"}."""
        name = name.strip().strip("/") or "app"
        if "/" in name or name.lower() in ("coulomb", f"{self.login().lower()}.github.io"):
            raise DeployError("a repository name of its own (not coulomb, nor your site's)")
        repo = f"{self.login()}/{name}"
        url = self.put_app(repo, self._files(repo, shared, source))
        site = self.site_repo()
        self.ensure_repo(site, "My site")
        return {"app": url, "repo": repo, "site_repo": site, "site": self.address(site)}

    def update(self, repo: str, shared: dict[str, bytes], source: str | None = None,
               branch: str = BRANCH) -> str:
        return self.put_app(repo, self._files(repo, shared, source), branch)

    def _files(self, repo: str, shared: dict[str, bytes], source: str | None) -> dict[str, bytes]:
        from .static_build import manifest

        return {**shared, **pages(self.base(repo)), MANIFEST: manifest(shared, source)}
