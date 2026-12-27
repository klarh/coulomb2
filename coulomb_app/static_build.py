"""The static app's files (design C.L.8): put them in a folder of any static
host and open it. The pages find their folder themselves (`page`), so the files
are the same wherever they are. On GitHub Pages they're in the site's own
repository, in app/ (`in_repo`): the site at https://you.github.io/NAME/, the app
at https://you.github.io/NAME/app/; uploaded to its root at first (GitHub's
uploader takes files, not folders), they move there at Start (`deploy`). `--base`
fixes the folder instead, for a host that serves its 404 page for other folders'
addresses too.

    python -m coulomb_app.static_build OUT [--base /app/] [--pyodide URL] [--apps social,chat] [--source URL]
    python -m coulomb_app.static_build OUT.zip --zip --source URL   # (to upload to a repository for a site)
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

from . import pwa
from .hosted import PYODIDE_CDN, STATIC, Web, _asset, pyodide_worker

EVERY_S = 5  # (how often the worker does its background work: it decides what's due)


# The folder, found by the page (a 404 page is served at any address in it): index.html's is its
# own, and noted (localStorage; a folder it's in, no longer: one it moved from); a 404 page's is the longest noted that the address is in, else
# the address's first app/ (a repository's: `in_repo`), else none (not the app's: not found).
_FIND = ("var p=location.pathname,k=[],b;try{k=JSON.parse(localStorage.getItem('coulomb.bases'))||[]}catch(e){}"
         "if(%s){b=p.replace(/[^/]*$/,'');if(k.indexOf(b)<0){"
         "k=k.filter(function(x){return b.indexOf(x)!=0});k.push(b);"
         "try{localStorage.setItem('coulomb.bases',JSON.stringify(k))}catch(e){}}}"
         "else{b=k.filter(function(x){return p.indexOf(x)==0}).sort(function(x,y){return y.length-x.length})[0];"
         "var m=p.match(/^.*?[/]app[/]/);b=b||(m?m[0]:'')}")


def page(base: str | None = None, index: bool = True) -> str:
    """index.html (`index`) or 404.html: for the folder at `base`, or wherever it is (None)."""
    if base is None:
        head = (f"<script>(function(){{{_FIND % ('true' if index else 'false')}if(!b)return;window.coulombBase=b;"
                "document.write('<script src=\"'+b+'display.js\"><\\/script><link rel=stylesheet href=\"'+b+'style.css\">"
                "<script src=\"'+b+'static.js\"><\\/script>')"
                "})()</script>")
        tail = ("<script>(function(){var b=window.coulombBase;"
                "if(!b){document.querySelector('main').textContent='Not found.';return}"
                "document.querySelector('a.me').href=b;"
                "document.write('<script src=\"'+b+'emoji.js\"><\\/script><script src=\"'+b+'app.js\"><\\/script>')"
                "})()</script>")
        me = "."
    else:
        b = html.escape(base, quote=True)
        head = (f"<script src='{b}display.js'></script><link rel=stylesheet href='{b}style.css'><script>window.coulombBase = {json.dumps(base)};</script>"
                f"<script src='{b}static.js'></script><script src='{b}emoji.js' defer></script>"
                f"<script src='{b}app.js' defer></script>")
        tail, me = "", b
    return ("<!doctype html><html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1,interactive-widget=resizes-content'>"
            f"<title>Coulomb</title>{head}</head><body class=app>"
            f"<header class='site app'><a class=me href='{me}'><b>Coulomb</b></a></header>"
            f"<main><p class=muted>Opening…</p></main>{tail}</body></html>")


MANIFEST = "version.json"  # {"version", "files", ?"source", ?"repo", ?"branch"}: what a copy of the app is


def built_at() -> int:
    """When this code was made (seconds since 1970), for telling which of two copies is newer:
    $SOURCE_DATE_EPOCH, else its commit's time, else its newest file's."""
    import os
    import subprocess

    if os.environ.get("SOURCE_DATE_EPOCH", "").isdigit():
        return int(os.environ["SOURCE_DATE_EPOCH"])
    top = Path(__file__).resolve().parent.parent
    if (top / ".git").exists():
        try:
            out = subprocess.run(["git", "-C", str(top), "log", "-1", "--format=%ct"], capture_output=True, check=False,
                                 text=True, timeout=10).stdout.strip()
            if out.isdigit():
                return int(out)
        except (OSError, subprocess.SubprocessError):
            pass
    pkgs = (top / p for p in ("coulomb", "coulomb_app", "microblog"))
    return int(max((f.stat().st_mtime for d in pkgs if d.is_dir() for f in d.rglob("*.py")), default=0))


def newer(a: dict, b: dict) -> bool:
    """Whether copy `a` (its version.json) was made after `b` (one that doesn't say: older)."""
    at = lambda m: m.get("built") if isinstance(m.get("built"), int) else -1
    return at(a) > at(b)


def files(base: str | None = None, pyodide: str = PYODIDE_CDN, apps=None, source: str | None = None,
          built: int | None = None) -> dict[str, bytes]:
    """The app's files, the same wherever their folder is (the pages find it, the worker finds
    the bundle beside itself); `base`: index.html and 404.html for that folder alone. version.json
    lists the others, with the version (their hash), when it was `built` (default: `built_at`) and
    `source`: where this copy is updated from."""
    if base is not None and not (base.startswith("/") and base.endswith("/")):
        raise ValueError("base: the folder's path on its host, from / to / (\"/\", \"/app/\")")
    bundle = Web._python_bundle(_Bundle())
    name = f"coulomb-{hashlib.sha256(bundle).hexdigest()[:12]}.zip"  # (a new one is fetched anew, not cached)
    out = {name: bundle, ".nojekyll": b"", "static.js": _asset("static.js")}
    for path in ("/app/style.css", "/app/display.js", "/app/emoji.js", "/app/emoji.json", "/app/app.js"):
        out[path[len("/app/"):]] = STATIC[path]()[1]
    out["sw.js"] = _asset("static_sw.js")  # (installable: each projection an app, pwa.APPS)
    for a in [a for a in pwa.APPS if apps is None or a in apps]:
        out[pwa.manifest_name(a)] = pwa.manifest(a, "./")
        for n in pwa.SIZES:
            out[pwa.icon_name(a, n)] = pwa.icon(n, a)
    config = {"pyodide": pyodide.rstrip("/") + "/", "bundle": name, "every": EVERY_S}
    if apps is not None:
        from .static_web import APPS

        apps = [a for a in apps if a]
        if set(apps) - set(APPS) or not {"social", "chat"} <= set(apps):
            raise ValueError(f"apps: social and chat, and gallery if wanted (not {', '.join(apps)})")
        config["apps"] = apps
    out["worker.js"] = pyodide_worker(config, "static_worker.js")
    return {**out, **pages(base), MANIFEST: manifest(out, source, built=built_at() if built is None else built)}


def version_of(shared: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    for name in sorted(shared):
        h.update(name.encode() + b"\0" + hashlib.sha256(shared[name]).digest())
    return h.hexdigest()[:16]


def manifest(shared: dict[str, bytes], source: str | None = None, **more) -> bytes:
    """version.json, for the files the same in every folder (`shared`)."""
    m = {"version": version_of(shared), "files": sorted(shared), **({"source": source} if source else {}), **more}
    return json.dumps(m, indent=1).encode()


def pages(base: str | None = None) -> dict[str, bytes]:
    """index.html and 404.html (for the folder at `base`, or wherever they are)."""
    return {"index.html": page(base).encode(), "404.html": page(base, index=False).encode()}


FOLDER = "app"  # (in a site's repository: its app)


def in_repo(got: dict[str, bytes]) -> dict[str, bytes]:
    """The app's files as a site's repository has them: in app/, and its 404 page at the root too
    (Pages serve the root's alone; the site has none, and it answers only in app/ for the app)."""
    out = {f"{FOLDER}/{k}": v for k, v in got.items()}
    out["404.html"] = pages()["404.html"]
    return out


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
    return {k: v for k, v in got.items() if k not in (MANIFEST, *pages())}


def build(out: str | Path, base: str | None = None, pyodide: str = PYODIDE_CDN, apps=None, source: str | None = None) -> Path:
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
    ap.add_argument("--base", default=None, help="the folder's path on its host, fixed (default: the pages find it)")
    ap.add_argument("--zip", action="store_true", help="OUT is a zip of the files, not a folder")
    ap.add_argument("--guide", metavar="ZIP_URL", default=None,
                    help="a folder for copies to update from (--source: its address), with a guide to setting "
                         "one up (the zip at ZIP_URL) instead of the app itself")
    ap.add_argument("--pyodide", default=PYODIDE_CDN)
    ap.add_argument("--apps", default=None, help="the app's parts, comma-separated (default: social,chat,gallery)")
    ap.add_argument("--source", default=None, help="where copies of it are updated from (its own address, if it's "
                    "to be installed from)")
    ap.add_argument("--deploy", metavar="OWNER/REPO", default=None,
                    help="put it in this GitHub repository's app/ (the site's: made if need be, Pages turned on; "
                         "a token in $GITHUB_TOKEN)")
    a = ap.parse_args(argv)
    apps = a.apps.split(",") if a.apps else None
    if a.deploy:
        import os

        from .deploy import GitHub

        gh = GitHub(os.environ.get("GITHUB_TOKEN") or sys.exit("$GITHUB_TOKEN: a token that can make "
                                                                  "repositories and turn Pages on"))
        got = files(None, a.pyodide, apps, a.source)
        print(gh.update(a.deploy, shared_of(got), a.source, make=True, built=json.loads(got[MANIFEST])["built"]))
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
