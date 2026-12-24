"""The static app's files (design C.L.8): put them in a folder of any static
host and open it. `base` is the folder's path on its host ("/" at a site's
root, "/app/" for https://you.github.io/app/: a repository "app" beside the site's
you/you.github.io). Not "/coulomb/" there: a site keeps its data in its own coulomb/,
which a repository of that name would hide.

    python -m coulomb_app.static_build OUT [--base /app/] [--pyodide URL] [--apps social,chat] [--source URL]
    python -m coulomb_app.static_build OUT.zip --zip --source URL   # (to upload to a repository "app")
    GITHUB_TOKEN=… python -m coulomb_app.static_build - --deploy you/app [--source URL]

--source: where copies are updated from (Settings -> Publishing -> This app): a copy of these files
served with CORS (a release's Pages, a server's /static-app/: `deploy`).

--apps: the app's parts, as the server's --web-apps (social and chat always; gallery is on
unless left out).

404.html is the app too, so an address inside the app (a chat, a post)
opens it on hosts that serve 404.html for what they don't have (GitHub
Pages does).
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import sys
from pathlib import Path

from .hosted import PYODIDE_CDN, STATIC, Web, _asset, pyodide_worker

EVERY_S = 5  # (how often the worker does its background work: it decides what's due)


def page(base: str) -> str:
    b = html.escape(base, quote=True)
    return ("<!doctype html><html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1,interactive-widget=resizes-content'>"
            f"<title>Coulomb</title><link rel=stylesheet href='{b}style.css'>"
            f"<script>window.coulombBase = {json.dumps(base)};</script>"
            f"<script src='{b}static.js'></script><script src='{b}emoji.js' defer></script>"
            f"<script src='{b}app.js' defer></script></head><body class=app>"
            f"<header class='site app'><a class=me href='{b}'><b>Coulomb</b></a></header>"
            "<main><p class=muted>Opening…</p></main></body></html>")


MANIFEST = "version.json"  # {"version", "files", ?"source", ?"repo", ?"branch"}: what a copy of the app is


def files(base: str = "/", pyodide: str = PYODIDE_CDN, apps=None, source: str | None = None) -> dict[str, bytes]:
    """The app's files for a folder at `base`. All but index.html and 404.html are the same
    wherever the folder is (the worker finds the bundle beside itself), so a copy is made
    (`deploy`) by fetching those and writing these two for its own folder. version.json
    lists them, with the version (their hash) and `source`: where this copy is updated from."""
    if not (base.startswith("/") and base.endswith("/")):
        raise ValueError("base: the folder's path on its host, from / to / (\"/\", \"/app/\")")
    bundle = Web._python_bundle(_Bundle())
    name = f"coulomb-{hashlib.sha256(bundle).hexdigest()[:12]}.zip"  # (a new one is fetched anew, not cached)
    out = {name: bundle, ".nojekyll": b"", "static.js": _asset("static.js")}
    for path in ("/app/style.css", "/app/emoji.js", "/app/emoji.json", "/app/app.js"):
        out[path[len("/app/"):]] = STATIC[path]()[1]
    config = {"pyodide": pyodide.rstrip("/") + "/", "bundle": name, "every": EVERY_S}
    if apps is not None:
        from .static_web import APPS

        apps = [a for a in apps if a]
        if set(apps) - set(APPS) or not {"social", "chat"} <= set(apps):
            raise ValueError(f"apps: social and chat, and gallery if wanted (not {', '.join(apps)})")
        config["apps"] = apps
    out["worker.js"] = pyodide_worker(config, "static_worker.js")
    return {**out, **pages(base), MANIFEST: manifest(out, source)}


def version_of(shared: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    for name in sorted(shared):
        h.update(name.encode() + b"\0" + hashlib.sha256(shared[name]).digest())
    return h.hexdigest()[:16]


def manifest(shared: dict[str, bytes], source: str | None = None, **more) -> bytes:
    """version.json, for the files the same in every folder (`shared`)."""
    m = {"version": version_of(shared), "files": sorted(shared), **({"source": source} if source else {}), **more}
    return json.dumps(m, indent=1).encode()


def pages(base: str) -> dict[str, bytes]:
    """The two files that name the folder."""
    return {"index.html": page(base).encode(), "404.html": page(base).encode()}


def zipped(got: dict[str, bytes]) -> bytes:
    """The folder's files as a zip (flat, the same bytes for the same files): to unzip and upload."""
    import io
    import zipfile

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name in sorted(got):
            z.writestr(zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0)), got[name])
    return out.getvalue()


def shared_of(got: dict[str, bytes]) -> dict[str, bytes]:
    """Of a folder's files, those the same wherever it is."""
    return {k: v for k, v in got.items() if k not in (MANIFEST, *pages("/"))}


def build(out: str | Path, base: str = "/", pyodide: str = PYODIDE_CDN, apps=None, source: str | None = None) -> Path:
    out = Path(out)
    got = files(base, pyodide, apps, source)
    out.mkdir(parents=True, exist_ok=True)
    for old in out.glob("coulomb-*.zip"):
        if old.name not in got:
            old.unlink()
    for name, data in got.items():
        (out / name).write_bytes(data)
    return out


class _Bundle:
    """(Web._python_bundle's self: what it needs, without a server.)"""

    _bundle = None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m coulomb_app.static_build", description=__doc__.split("\n\n")[0])
    ap.add_argument("out")
    ap.add_argument("--base", default="/app/", help="the folder's path on its host (default /app/: a repository "
                    "named app, on GitHub Pages)")
    ap.add_argument("--zip", action="store_true", help="OUT is a zip of the files, not a folder")
    ap.add_argument("--guide", metavar="ZIP_URL", default=None,
                    help="a folder for copies to update from (--source: its address), with a guide to setting "
                         "one up (the zip at ZIP_URL) instead of the app itself")
    ap.add_argument("--pyodide", default=PYODIDE_CDN)
    ap.add_argument("--apps", default=None, help="the app's parts, comma-separated (default: social,chat,gallery)")
    ap.add_argument("--source", default=None, help="where copies of it are updated from (its own address, if it's "
                    "to be installed from)")
    ap.add_argument("--deploy", metavar="OWNER/REPO", default=None,
                    help="push it to this GitHub repository's default branch (the repository made if need be, "
                         "Pages turned on; a token in $GITHUB_TOKEN)")
    a = ap.parse_args(argv)
    apps = a.apps.split(",") if a.apps else None
    if a.deploy:
        import os

        from .deploy import GitHub

        gh = GitHub(os.environ.get("GITHUB_TOKEN") or sys.exit("$GITHUB_TOKEN: a token that can make "
                                                                  "repositories and turn Pages on"))
        got = files("/", a.pyodide, apps, a.source)  # (its pages: for the repository's own folder)
        print(gh.update(a.deploy, shared_of(got), a.source, make=True))
        return 0
    if a.zip:
        Path(a.out).write_bytes(zipped(files(a.base, a.pyodide, apps, a.source)))
        print(a.out)
        return 0
    if a.guide:
        from .deploy import guide

        if not a.source:
            sys.exit("--guide: give --source, the folder's own address")
        out = build(a.out, a.base, a.pyodide, apps, a.source)
        (out / "404.html").unlink()
        (out / "index.html").write_text(guide(a.source.rstrip("/") + "/", a.guide))
        print(out)
        return 0
    print(build(a.out, a.base, a.pyodide, apps, a.source))
    return 0


__all__ = ["build", "main", "page"]

if __name__ == "__main__":
    sys.exit(main())
