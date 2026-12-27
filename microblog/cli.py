"""`mb`: the microblog app on the command line.

    mb -C me init --name Alice --location https://alice.example/
    mb -C me post "hello #coulomb"
    mb -C me follow c1i… https://bob.example/ [--recent 30]
    mb -C me sync && mb -C me timeline
    mb -C me publish ./site [--git --push | --s3 URL]

The device directory is a normal Coulomb repo: `coulomb -C me …` works on it
too. Extra devices (each builds and publishes the pages its posts affect):
    coulomb -C phone join c1i… https://alice.example/   → a request
    coulomb -C me device-grant <request> && mb -C me publish ./site
    coulomb -C phone refresh && coulomb -C phone bootstrap
    mb -C phone post "from the phone" && mb -C phone publish ./site
"""

from __future__ import annotations

import argparse
import mimetypes
import os
import sys
from pathlib import Path

from coulomb.ids import (
    identity_text,
    object_text,
    owner_of,
    parse_identity,
    parse_object,
)
from coulomb.repo import Repo
from coulomb.transport import DirTarget, make_target
from coulomb.vault import VaultError, cli_vault, write_atomic

from .app import App
from .views import when


def _new_vault(args):
    """Seal a new device's keys under a passphrase, unless --plaintext."""
    if args.plaintext:
        print("warning: this device's keys are stored unencrypted (--plaintext)", file=sys.stderr)
        return None
    return cli_vault(args.dir, create=True, confirm=True)


def _app(args) -> App:
    return App(Repo.open(args.dir, vault=cli_vault(args.dir)))


def _plain_when(ms):
    import re

    return re.sub(r"<[^>]+>", "", when(ms))


def _line(app: App, e, indent: str = "") -> str:
    rec = e.record or {}
    head = f"{indent}{app.shown_name(e.owner)} · {_plain_when(e.created)}"
    if rec.get("type", "").endswith("repost@1"):
        from .schema import first_oid

        t = first_oid(rec, "repost")
        inner = app.store.entity(t) if t else None
        body = f"↻ reposted: {(inner.record or {}).get('text', '')[:160]}" if inner and inner.live else "↻ reposted"
    else:
        body = str(rec.get("text", ""))[:280].replace("\n", " ")
    return f"{head}\n{indent}  {body}\n{indent}  {object_text(e.id)}"


def cmd_init(args):
    repo, rec = Repo.new(args.dir, args.location, recovery=args.recovery, threshold=args.recovery,
                         vault=_new_vault(args), signing=args.signing)
    for i, k in enumerate(rec):
        write_atomic(Path(args.dir) / f"recovery-{i}.key", k.seed)  # 0600 from the start
    app = App(repo)
    app.set_profile(args.name, args.bio)
    print(identity_text(repo.iid))
    print(f"wrote {len(rec)} recovery key(s) to {args.dir}/recovery-*.key: move them OFFLINE", file=sys.stderr)


def cmd_profile(args):
    app = _app(args)
    avatar = Path(args.avatar).read_bytes() if args.avatar else None
    app.set_profile(args.name, args.bio, avatar)


def cmd_post(args):
    app = _app(args)
    images = []
    for path in args.image:
        mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
        images.append((Path(path).read_bytes(), mime, args.alt or ""))
    eid = app.post(args.text, parse_object(args.reply) if args.reply else None,
                   parse_object(args.quote) if args.quote else None, images)
    print(object_text(eid))


def cmd_simple(fn_name):
    def run(args):
        app = _app(args)
        getattr(app, fn_name)(parse_object(args.id))

    return run


def cmd_follow(args):
    _app(args).follow(parse_identity(args.identity), args.url, args.recent)


def cmd_unfollow(args):
    _app(args).unfollow(parse_identity(args.identity))


def cmd_following(args):
    app = _app(args)
    for iid, locs in app.following().items():
        print(f"{app.shown_name(iid)}  {identity_text(iid)}  {' '.join(locs)}")


def cmd_sync(args):
    app = _app(args)
    for iid, r in app.sync().items():
        status = "unchanged" if r.unchanged else (
            f"+{len(r.added)} ~{len(r.updated)} -{len(r.deleted)}"
            + (f" ({len(r.unavailable)} unavailable)" if r.unavailable else ""))
        print(f"{app.shown_name(iid)}: {status}")


def cmd_timeline(args):
    app = _app(args)
    for e in app.timeline(args.n):
        print(_line(app, e) + "\n")


def cmd_notifications(args):
    app = _app(args)
    verbs = {"reply": "replied", "quote": "quoted you", "mention": "mentioned you", "like": "liked",
             "repost": "reposted", "react": "reacted to", "follow": "followed you"}
    for n in app.notifications(args.n):
        what = ""
        if n.target != app.me and owner_of(n.target) == app.me:
            t = app.store.entity(n.target)
            what = f": “{((t.record or {}).get('text', '') if t else '')[:60]}”"
        text = (n.entity.record or {}).get("text")
        print(f"{app.shown_name(n.entity.owner)} {verbs[n.kind]}{what}" + (f"\n  {text[:200]}" if text else ""))


def cmd_thread(args):
    app = _app(args)
    anc, e, replies = app.thread(parse_object(args.id))
    for a in anc:
        ae = app.store.entity(a)
        print(_line(app, ae) if ae and ae.live else f"[{object_text(a)}: not available here]")
    if e is not None:
        print(">> " + _line(app, e, "   ").lstrip())
    for r in replies:
        print(_line(app, r, "    "))


def cmd_build(args):
    r = _app(args).build()
    print(f"{len(r.changed_entities)} entities changed" + (f", checkpoint {r.checkpoint['seq']}" if r.checkpoint else ""))


def cmd_publish(args):
    app = _app(args)
    try:
        target = make_target(args.out, git=args.git, push=args.push, s3=args.s3, prefix=args.prefix, github=args.github)
    except ValueError as e:
        sys.exit(str(e))
    if args.simple:
        out = app.publish(target)
        print(f"wrote {len(out['written'])}, deleted {len(out['deleted'])}")
    else:
        from coulomb.cli import publish_round

        publish_round(app.repo, target, render=lambda _repo: app.render())


def cmd_view(args):
    t = DirTarget(args.out)
    for path, data in _app(args).local_view(args.n).items():
        t.put(path, data)
    print(f"wrote {Path(args.out) / 'index.html'}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="mb", description=__doc__.split("\n\n")[0])
    p.add_argument("-C", "--dir", default=os.environ.get("COULOMB_DIR", ".coulomb"), help="device state directory")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="create an identity and profile")
    s.add_argument("--name", required=True)
    s.add_argument("--bio")
    s.add_argument("--location", action="append", required=True, help="site base URL (ending in /)")
    s.add_argument("--recovery", type=int, default=1)
    s.add_argument("--plaintext", action="store_true", help="don't encrypt the keys (development only)")
    s.add_argument("--signing", choices=["classic", "standard", "all"], default="standard",
                   help="standard (default): Ed25519 + ML-DSA-65 for identity records and checkpoints; all: for "
                        "everything; classic: Ed25519 only")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("profile", help="update name / bio / avatar")
    s.add_argument("--name")
    s.add_argument("--bio")
    s.add_argument("--avatar", help="image file")
    s.set_defaults(fn=cmd_profile)

    s = sub.add_parser("post")
    s.add_argument("text")
    s.add_argument("--reply", help="post id being replied to")
    s.add_argument("--quote", help="post id being quoted")
    s.add_argument("--image", action="append", default=[])
    s.add_argument("--alt", help="alt text for images")
    s.set_defaults(fn=cmd_post)

    for name in ("like", "unlike", "repost", "unrepost", "delete"):
        s = sub.add_parser(name)
        s.add_argument("id")
        s.set_defaults(fn=cmd_simple(name))

    s = sub.add_parser("follow")
    s.add_argument("identity")
    s.add_argument("url")
    s.add_argument("--recent", type=int, metavar="DAYS", help="only sync their last DAYS of posts")
    s.set_defaults(fn=cmd_follow)
    s = sub.add_parser("unfollow")
    s.add_argument("identity")
    s.set_defaults(fn=cmd_unfollow)
    sub.add_parser("following").set_defaults(fn=cmd_following)
    sub.add_parser("sync").set_defaults(fn=cmd_sync)

    for name, fn in (("timeline", cmd_timeline), ("notifications", cmd_notifications)):
        s = sub.add_parser(name)
        s.add_argument("-n", type=int, default=30)
        s.set_defaults(fn=fn)
    s = sub.add_parser("thread")
    s.add_argument("id")
    s.set_defaults(fn=cmd_thread)

    sub.add_parser("build", help="fold, index and sign").set_defaults(fn=cmd_build)
    s = sub.add_parser("publish", help="publish protocol files + rendered site")
    s.add_argument("out", nargs="?")
    s.add_argument("--git", action="store_true")
    s.add_argument("--push", action="store_true")
    s.add_argument("--s3", metavar="ENDPOINT/BUCKET")
    s.add_argument("--github", metavar="OWNER/REPO[@BRANCH]",
                   help="GitHub repository branch via the API (token in COULOMB_GITHUB_TOKEN; default branch gh-pages)")
    s.add_argument("--prefix", default="")
    s.add_argument("--simple", action="store_true", help="mirror only, no publish round (one publishing device)")
    s.set_defaults(fn=cmd_publish)
    s = sub.add_parser("view", help="write a private local HTML timeline")
    s.add_argument("out")
    s.add_argument("-n", type=int, default=100)
    s.set_defaults(fn=cmd_view)

    args = p.parse_args(argv)
    try:
        args.fn(args)
    except VaultError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
