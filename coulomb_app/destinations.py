"""Where an identity's site goes: the destination kinds the app knows, how
their settings split into public fields and secrets, and how a destination
becomes a `coulomb.transport` target.

A destination is a dict kept in the identity's `profile.json`:

    {"id": "d…", "kind": "github", "repo": "you/site", "branch": "gh-pages",
     "location": "https://you.github.io/site/", "home": true, "required": true}

Its secret fields (a token, an S3 secret key) never go there; they are
sealed in the identity's `secrets.sealed`, keyed by the destination id.

`location` is the site address this destination serves (optional): one of
the identity's canonical locations, an address being retired (it keeps
getting updates, so old links still find the identity and learn its new
addresses), or none (a plain copy, e.g. a backup).

Roles:
  home      exactly one per identity (if it has any destination): a host
            that serves one of the identity's site addresses (the canonical
            locations). Publish rounds run against it (pull other devices, merge, build, compare-and-swap
            the head, confirm: design C.D). Always required.
  mirror    every other destination: receives what this device published
            once the home round is confirmed (never an unconfirmed head).
            `required` mirrors must be caught up before a change counts as
            published; optional ones are best effort, retried quietly.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

from coulomb.identity import valid_location
from coulomb.ids import b32
from coulomb.transport import FolderTarget, GitHubTarget, S3Target


@dataclass(frozen=True)
class Kind:
    title: str
    fields: tuple[str, ...]  # public settings; the first ones listed are required
    required: tuple[str, ...]
    secrets: tuple[str, ...] = ()
    web: bool = True  # usable from a browser
    shown: tuple[str, ...] = ()  # what describes it (default: the required fields)

    def describe(self, cfg: dict) -> str:
        shown = self.shown or self.required or self.fields[:1]
        return self.title + " " + " ".join(str(cfg[f]) for f in shown if cfg.get(f))


KINDS = {
    # a coulomb content host (C.L.1): `url` its /host/ service, `key` its key
    # (base32), `name` the site's name there; `invite` the one-time code that
    # claims it (needed once, by the first device); `sites` where its sites
    # are, when not under the server's /s/
    "host": Kind("Coulomb host", ("url", "key", "name", "sites"), ("url", "key", "name"), ("invite",),
                 shown=("url", "name")),
    "github": Kind("GitHub", ("repo", "branch", "prefix", "api"), ("repo",), ("token",)),
    "s3": Kind("S3", ("endpoint", "bucket", "region", "prefix", "access_key"), ("endpoint", "bucket", "access_key"),
               ("secret_key",)),
    # a folder on this device (FolderTarget: claimed for the identity; an occupied
    # folder only with adopt=True, its existing files backed up before replaced)
    "dir": Kind("Folder", ("path", "adopt"), ("path",), web=False),
    # the same from a browser (webfolder: a shadow copy here, copied to the
    # folder the user picked; `folder_name` is only for display)
    "webdir": Kind("Folder", ("folder_name", "adopt"), ()),
}


class DestinationError(ValueError):
    pass


def new_id() -> str:
    return "d" + b32(os.urandom(5))


def normalize(cfg: dict) -> dict:
    """Validate a destination's settings (secrets included, if given) and
    fill in defaults. Unknown fields are dropped."""
    kind = KINDS.get(cfg.get("kind", ""))
    if kind is None:
        raise DestinationError(f"unknown destination kind {cfg.get('kind')!r}")
    if not kind.web and sys.platform == "emscripten":
        raise DestinationError(f"a {kind.title} destination can't be used from a browser")
    out = {"id": cfg.get("id") or new_id(), "kind": cfg["kind"], "home": bool(cfg.get("home")),
           "required": bool(cfg.get("required", True)) or bool(cfg.get("home"))}
    for f in kind.fields + kind.secrets:
        v = cfg.get(f)
        if isinstance(v, str):
            v = v.strip()
        if v:
            out[f] = v
    loc = (cfg.get("location") or "").strip()
    if loc:
        loc = loc if loc.endswith("/") else loc + "/"
        if not valid_location(loc):
            raise DestinationError(f"{loc} isn't a usable site address (https://…/)")
        out["location"] = loc
    missing = [f for f in kind.required if not out.get(f)]
    if missing:
        raise DestinationError(f"{kind.title}: missing {', '.join(missing)}")
    if out["kind"] == "github":
        out.setdefault("branch", "gh-pages")
    return out


def split(cfg: dict) -> tuple[dict, dict]:
    """(public settings, secrets)."""
    secret = KINDS[cfg["kind"]].secrets
    return ({k: v for k, v in cfg.items() if k not in secret},
            {k: v for k, v in cfg.items() if k in secret and v})


def describe(cfg: dict) -> str:
    return KINDS[cfg["kind"]].describe(cfg)


def build(cfg: dict, secrets: dict | None = None, github_request=None, owner: str = "",
          folders: Path | None = None, signer=None, net=None):
    """The transport target for a destination. Without secrets it still
    names the target (its journal cursor), it just can't authenticate.
    `owner`: the identity (text) a folder is claimed for. `signer`, `net`:
    the device's signed calls (a content host)."""
    s = secrets or {}
    k = cfg["kind"]
    if k == "host":
        from coulomb.host import HostTarget
        from coulomb.ids import unb32

        sites = cfg.get("sites") or cfg["url"].rsplit("host/", 1)[0] + "s/"
        return HostTarget({"url": cfg["url"], "key": unb32(cfg["key"])}, f"{sites}{cfg['name']}/", signer, net,
                          code=unb32(s["invite"]) if s.get("invite") else None, name=cfg["name"])
    if k == "github":
        return GitHubTarget(cfg["repo"], cfg.get("branch") or "gh-pages", s.get("token"), prefix=cfg.get("prefix", ""),
                            request=github_request, api=cfg.get("api"))
    if k == "s3":
        return S3Target(cfg["endpoint"], cfg["bucket"], cfg["access_key"], s.get("secret_key") or "",
                        region=cfg.get("region") or "us-east-1", prefix=cfg.get("prefix", ""))
    if k == "dir":
        return FolderTarget(cfg["path"], owner, adopt=bool(cfg.get("adopt")))
    if k == "webdir":
        from .webfolder import ShadowFolderTarget

        return ShadowFolderTarget(folders or Path("folders"), cfg["id"])
    raise DestinationError(f"unknown destination kind {k!r}")
