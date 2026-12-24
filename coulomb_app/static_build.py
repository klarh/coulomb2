"""The static app's files (design C.L.8): put them in a folder of any static
host and open it. `base` is the folder's path on its host ("/" at a site's
root, "/app/" for https://you.github.io/app/: a repository "app" beside the site's
you/you.github.io). Not "/coulomb/" there: a site keeps its data in its own coulomb/,
which a repository of that name would hide.

    python -m coulomb_app.static_build OUT [--base /app/] [--pyodide URL] [--apps social,chat]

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


def build(out: str | Path, base: str = "/", pyodide: str = PYODIDE_CDN, apps=None) -> Path:
    if not (base.startswith("/") and base.endswith("/")):
        raise ValueError("base: the folder's path on its host, from / to / (\"/\", \"/coulomb/\")")
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    bundle = Web._python_bundle(_Bundle())
    name = f"coulomb-{hashlib.sha256(bundle).hexdigest()[:12]}.zip"  # (a new one is fetched anew, not cached)
    for old in out.glob("coulomb-*.zip"):
        old.unlink()
    (out / name).write_bytes(bundle)
    for path in ("/app/style.css", "/app/emoji.js", "/app/emoji.json", "/app/app.js"):
        (out / path[len("/app/"):]).write_bytes(STATIC[path]()[1])
    (out / "static.js").write_bytes(_asset("static.js"))
    config = {"pyodide": pyodide.rstrip("/") + "/", "bundle": base + name, "every": EVERY_S}
    if apps is not None:
        from .static_web import APPS

        apps = [a for a in apps if a]
        if set(apps) - set(APPS) or not {"social", "chat"} <= set(apps):
            raise ValueError(f"apps: social and chat, and gallery if wanted (not {', '.join(apps)})")
        config["apps"] = apps
    (out / "worker.js").write_bytes(pyodide_worker(config, "static_worker.js"))
    for f in ("index.html", "404.html"):
        (out / f).write_text(page(base))
    (out / ".nojekyll").write_bytes(b"")
    return out


class _Bundle:
    """(Web._python_bundle's self: what it needs, without a server.)"""

    _bundle = None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m coulomb_app.static_build", description=__doc__.split("\n\n")[0])
    ap.add_argument("out")
    ap.add_argument("--base", default="/")
    ap.add_argument("--pyodide", default=PYODIDE_CDN)
    ap.add_argument("--apps", default=None, help="the app's parts, comma-separated (default: social,chat,gallery)")
    a = ap.parse_args(argv)
    print(build(a.out, a.base, a.pyodide, a.apps.split(",") if a.apps else None))
    return 0


__all__ = ["build", "main", "page"]

if __name__ == "__main__":
    sys.exit(main())
