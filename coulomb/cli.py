"""`coulomb` command line: a thin wrapper over Repo."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .codec import decode, encode
from .ids import b32, identity_text, object_text, parse_identity, parse_object, unb32
from .index import links_prefix
from .repo import Repo
from .sync import ALL, Selection, audit_source, lookup
from .transport import DirTarget, GitTarget, HttpFetcher, S3Target

POST = "coulomb.microblog.post@1"


def _repo(args) -> Repo:
    return Repo.open(args.dir)


def cmd_init(args):
    repo, rec = Repo.new(args.dir, args.location, recovery=args.recovery, threshold=args.threshold, label=args.label)
    for i, k in enumerate(rec):
        p = Path(args.dir) / f"recovery-{i}.key"
        p.write_bytes(k.seed)
        os.chmod(p, 0o600)
    print(identity_text(repo.iid))
    print(f"wrote {len(rec)} recovery key(s) to {args.dir}/recovery-*.key: move them OFFLINE", file=sys.stderr)


def cmd_whoami(args):
    repo = _repo(args)
    a = repo.authority
    print(identity_text(repo.iid))
    print(f"generation {a.gen} revision {a.rev}")
    for loc in a.locations:
        print(f"location {loc}")
    for wid, g in a.writers.items():
        mine = " (this device)" if wid == repo.keys.get("wid") else ""
        print(f"writer {b32(wid)} {g['label']} end={g['end']}{mine}")


def cmd_post(args):
    repo = _repo(args)
    rec = {"type": args.type, "text": args.text}
    links = [["reply", parse_object(r)] for r in args.reply]
    links += [["about", u] for u in args.about]
    if links:
        rec["links"] = sorted(links, key=encode)
    print(object_text(repo.create(rec)))


def cmd_edit(args):
    repo = _repo(args)
    eid = parse_object(args.id)
    old = repo.get(eid)
    rec = {**(old.record or {"type": POST}), "text": args.text}
    rec.pop("nonce", None)
    repo.edit(eid, rec)


def cmd_delete(args):
    _repo(args).delete(parse_object(args.id))


def cmd_build(args):
    r = _repo(args).build()
    print(f"{len(r.changed_entities)} entities changed, {len(r.erased)} objects erased")
    if r.checkpoint:
        print(f"mine checkpoint seq {r.checkpoint['seq']}")
    if r.full_checkpoint:
        print(f"full checkpoint seq {r.full_checkpoint['seq']}")


def _target(args):
    if args.s3:
        endpoint, _, bucket = args.s3.rpartition("/")
        ak, sk = os.environ.get("COULOMB_S3_ACCESS_KEY"), os.environ.get("COULOMB_S3_SECRET_KEY")
        if not (endpoint and bucket and ak and sk):
            sys.exit("--s3 ENDPOINT/BUCKET with COULOMB_S3_ACCESS_KEY / COULOMB_S3_SECRET_KEY set")
        return S3Target(endpoint, bucket, ak, sk, region=os.environ.get("COULOMB_S3_REGION", "us-east-1"),
                        prefix=args.prefix)
    if not args.out:
        sys.exit("give an output directory, or --s3")
    return GitTarget(args.out, push=args.push) if args.git else DirTarget(args.out)


def cmd_publish(args):
    repo = _repo(args)
    out = repo.publish(_target(args))
    print(f"wrote {len(out['written'])}, deleted {len(out['deleted'])}")
    if args.notify:
        print(f"hints accepted by {repo.notify(args.notify)}/{len(args.notify)} endpoint(s)")


def cmd_gc(args):
    print(f"removed {_repo(args).gc()} unreferenced local tree nodes")


def cmd_lookup(args):
    repo = _repo(args)
    r = lookup(repo.store, parse_object(args.id), HttpFetcher(), args.url)
    print(r.status, r.reason)
    if r.record is not None:
        print(r.record)


def cmd_audit(args):
    rep = audit_source(parse_identity(args.identity), args.url, HttpFetcher())
    print("OK" if rep.ok else "FAILED", f"checkpoint {rep.checkpoint_seq}")
    for m in rep.mismatched:
        print(f"  index {m}: recomputed root differs from the signed one")
    for m in rep.unchecked:
        print(f"  index {m}: unknown rule, not checked")
    for pr in rep.problems:
        print(f"  {pr}")
    sys.exit(0 if rep.ok else 1)


def cmd_ls(args):
    repo = _repo(args)
    for eid, src in repo.store.q("SELECT id, src FROM entities ORDER BY id"):
        e = repo.get(eid)
        text = (e.record or {}).get("text", "") if e.live else "[deleted]"
        tag = "" if src is None else " (imported)"
        print(f"{object_text(eid)}{tag}\n    {text[:70]}")


def cmd_show(args):
    e = _repo(args).get(parse_object(args.id))
    if e is None:
        sys.exit("unknown")
    print({"entry": e.entry, "record": e.record, "imported": e.src is not None})


def cmd_follow(args):
    repo = _repo(args)
    iid = parse_identity(args.identity)
    if args.all:
        sels = [ALL]
    else:
        sels = [Selection("links", links_prefix("reply", repo.iid))]
    repo.follow(iid, args.url, sels)


def cmd_sync(args):
    repo = _repo(args)
    for iid, r in repo.sync(HttpFetcher()).items():
        status = "unchanged" if r.unchanged else (
            f"+{len(r.added)} ~{len(r.updated)} -{len(r.deleted)} dropped {len(r.dropped)} "
            f"unavailable {len(r.unavailable)} ({r.nodes_fetched} nodes)")
        print(f"{identity_text(iid)[:20]}… cp {r.checkpoint_seq}: {status}")


def cmd_pull(args):
    for wid, r in _repo(args).pull(HttpFetcher()).items():
        print(f"writer {b32(wid)}: {r}")


def cmd_join(args):
    iid = parse_identity(args.identity)
    data = HttpFetcher().get(args.url + "coulomb/identity.cbor", mutable=True)
    if data is None:
        sys.exit("no identity at that location")
    repo = Repo.join(args.dir, iid, decode(data), args.label)
    print("give this request to the controller device (coulomb writer-grant):")
    print(b32(encode(repo.writer_request())))


def cmd_writer_grant(args):
    repo = _repo(args)
    print(b32(repo.grant_writer(decode(unb32(args.request)))))
    print("now publish, then on the new device run: coulomb refresh", file=sys.stderr)


def cmd_refresh(args):
    repo = _repo(args)
    repo.refresh_identity(HttpFetcher())
    print("writer granted" if repo.keys.get("wid") else "not granted yet")


def main(argv=None):
    p = argparse.ArgumentParser(prog="coulomb")
    p.add_argument("-C", "--dir", default=os.environ.get("COULOMB_DIR", ".coulomb"), help="device state directory")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="create a new identity on this device")
    s.add_argument("--location", action="append", required=True, help="base URL ending in /")
    s.add_argument("--recovery", type=int, default=1)
    s.add_argument("--threshold", type=int, default=1)
    s.add_argument("--label", default="primary")
    s.set_defaults(fn=cmd_init)

    sub.add_parser("whoami").set_defaults(fn=cmd_whoami)

    s = sub.add_parser("post")
    s.add_argument("text")
    s.add_argument("--reply", action="append", default=[], help="object id being replied to")
    s.add_argument("--about", action="append", default=[], help="URL this post discusses")
    s.add_argument("--type", default=POST)
    s.set_defaults(fn=cmd_post)

    s = sub.add_parser("edit")
    s.add_argument("id")
    s.add_argument("text")
    s.set_defaults(fn=cmd_edit)

    s = sub.add_parser("delete")
    s.add_argument("id")
    s.set_defaults(fn=cmd_delete)

    sub.add_parser("build").set_defaults(fn=cmd_build)

    s = sub.add_parser("publish", help="publish this device's files (directory, git tree, or S3)")
    s.add_argument("out", nargs="?")
    s.add_argument("--git", action="store_true", help="out is in a git working tree: commit after publishing")
    s.add_argument("--push", action="store_true", help="with --git: also push")
    s.add_argument("--s3", metavar="ENDPOINT/BUCKET", help="S3-compatible target (credentials from env)")
    s.add_argument("--prefix", default="", help="key prefix within the bucket")
    s.add_argument("--notify", action="append", default=[], metavar="URL", help="send a push hint afterwards")
    s.set_defaults(fn=cmd_publish)

    sub.add_parser("gc", help="drop unreferenced local tree nodes").set_defaults(fn=cmd_gc)

    s = sub.add_parser("lookup", help="verified lookup of one object in its owner's repository")
    s.add_argument("id")
    s.add_argument("url", nargs="*", help="owner locations (if not already known)")
    s.set_defaults(fn=cmd_lookup)

    s = sub.add_parser("audit", help="replay a repository's history and check its signed roots")
    s.add_argument("identity")
    s.add_argument("url", nargs="+")
    s.set_defaults(fn=cmd_audit)

    sub.add_parser("ls").set_defaults(fn=cmd_ls)
    s = sub.add_parser("show")
    s.add_argument("id")
    s.set_defaults(fn=cmd_show)

    s = sub.add_parser("follow")
    s.add_argument("identity")
    s.add_argument("url", nargs="+")
    s.add_argument("--all", action="store_true", help="mirror all current content (default: replies to me)")
    s.set_defaults(fn=cmd_follow)

    sub.add_parser("sync").set_defaults(fn=cmd_sync)
    sub.add_parser("pull", help="fetch this identity's other devices' commits").set_defaults(fn=cmd_pull)

    s = sub.add_parser("join", help="set up this device for an existing identity")
    s.add_argument("identity")
    s.add_argument("url")
    s.add_argument("--label", default="device")
    s.set_defaults(fn=cmd_join)

    s = sub.add_parser("writer-grant")
    s.add_argument("request")
    s.set_defaults(fn=cmd_writer_grant)

    sub.add_parser("refresh").set_defaults(fn=cmd_refresh)

    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
