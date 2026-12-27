"""`coulomb` command line: a thin wrapper over Repo."""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from .codec import decode, encode
from .identity import describe_policy, policy_warnings
from .ids import b32, identity_text, object_text, parse_identity, parse_object, unb32
from .index import links_prefix
from .repo import Repo
from .suites import SIGN_DEFAULT, SIGN_PRESETS
from .sync import ALL, Selection, audit_source, lookup, served_by
from .transport import HttpFetcher, make_target, round_fetcher
from .vault import VaultError, change_passphrase, cli_vault, write_atomic

POST = "coulomb.microblog.post@1"


def _new_vault(args):
    """Seal a new device's keys under a passphrase, unless --plaintext."""
    if args.plaintext:
        print("warning: this device's keys are stored unencrypted (--plaintext)", file=sys.stderr)
        return None
    return cli_vault(args.dir, create=True, confirm=True)


def _repo(args) -> Repo:
    return Repo.open(args.dir, vault=cli_vault(args.dir))


def cmd_init(args):
    repo, rec = Repo.new(args.dir, args.location, recovery=args.recovery, threshold=args.threshold, label=args.label,
                         recovery_locations=args.recovery_location or (), location_threshold=args.location_threshold,
                         controller_factor=args.controller_recovers, vault=_new_vault(args), signing=args.signing)
    print(identity_text(repo.iid))
    _write_recovery(args.dir, rec, repo.recovery_policy(rec[0].seed), "recovery")


def _write_recovery(d, keys, policy, stem):
    for i, k in enumerate(keys):
        write_atomic(Path(d) / f"{stem}-{i}.key", k.seed)  # 0600 from the start
    print(f"wrote {len(keys)} recovery key(s) to {d}/{stem}-*.key: move them OFFLINE, to different places",
          file=sys.stderr)
    print("recovery needs: " + " OR ".join(f"({s})" for s in describe_policy(policy)), file=sys.stderr)
    for w in policy_warnings(policy):
        print("warning: " + w, file=sys.stderr)


def cmd_whoami(args):
    repo = _repo(args)
    a = repo.authority
    print(identity_text(repo.iid))
    print(f"generation {a.gen} revision {a.rev}")
    print(f"signatures {repo.signing or 'custom'}")
    print(f"device key {b32(repo.device_key)}" + (" (admin)" if repo.is_admin else "")
          + (" (publisher)" if repo.is_publisher() else ""))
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
    try:
        return make_target(args.out, git=args.git, push=args.push, s3=args.s3, prefix=args.prefix, github=args.github)
    except ValueError as e:
        sys.exit(str(e))


def publish_round(repo: Repo, target, render=None, fetcher=None) -> dict:
    """One multi-device publish (C.D): rounds until the live head is ours and
    covers every device's commits. Returns the last round's report."""
    from .repo import PublishConflict

    try:
        rep = repo.sync_publish(round_fetcher(target, repo.authority.locations, fetcher), target, render=render)
    except PublishConflict as e:
        sys.exit(f"gave up: {e} (another device keeps publishing; try again)")
    last = rep["last"]
    print(f"wrote {len(last.get('written', []))}, deleted {len(last.get('deleted', []))}"
          + (f" ({rep['rounds']} rounds)" if rep["rounds"] > 1 else ""))
    for w in repo.factor_problems() if rep.get("factors") else ():
        print("warning: " + w, file=sys.stderr)
    return rep


def cmd_publish(args):
    repo = _repo(args)
    if args.simple:
        out = repo.publish(_target(args))
        print(f"wrote {len(out['written'])}, deleted {len(out['deleted'])}")
    else:
        publish_round(repo, _target(args))
    if args.notify:
        print(f"hints accepted by {repo.notify(args.notify)}/{len(args.notify)} endpoint(s)")


def cmd_gc(args):
    print(f"removed {_repo(args).gc()} unreferenced local tree nodes")


def cmd_reindex(args):
    st = _repo(args).rebuild_index()
    n = st.q1("SELECT COUNT(*) FROM entities")[0]
    print(f"rebuilt index.sqlite from files/: {n} entities")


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
    fetcher = HttpFetcher()
    data = fetcher.get(args.url + "coulomb/identity.cbor", mutable=True)
    if data is None:
        sys.exit("no identity at that location")
    repo = Repo.join(args.dir, iid, decode(data), args.label, vault=_new_vault(args),
                     served=served_by(data, args.url, None, fetcher))
    print("give this request to an admin device (coulomb device-grant):")
    print(b32(encode(repo.device_request(args.inbox or None))))


def cmd_device_grant(args):
    repo = _repo(args)
    req = decode(unb32(args.request))
    scope = {"types": args.types, "delete": args.allow_delete} if args.types else None
    wid = repo.grant_device(req, scope=scope)
    print(f"granted writer {b32(wid)}", file=sys.stderr)
    if args.admin:
        print("admin cert (on the new device: coulomb admin-install <cert>):", file=sys.stderr)
        print(b32(encode(repo.issue_admin(req))))
    print("now publish, then on the new device run: coulomb refresh", file=sys.stderr)


def cmd_admin_cert(args):
    print(b32(encode(_repo(args).issue_admin(decode(unb32(args.request))))))


def cmd_admin_install(args):
    repo = _repo(args)
    repo.refresh_identity(HttpFetcher())
    repo.install_admin(decode(unb32(args.cert)))
    print("this device is now an admin")


def cmd_admin_revoke(args):
    repo = _repo(args)
    repo.revoke_admin(unb32(args.key), publisher=not args.keep_publisher)
    print("revoked; publish to make it stick", file=sys.stderr)


def cmd_refresh(args):
    repo = _repo(args)
    repo.refresh_identity(HttpFetcher())
    if repo.store.anchor(repo.iid) and not repo.store.anchor_complete(repo.iid):
        r = repo.refresh(HttpFetcher())
        print(f"anchored at checkpoint {r['checkpoint']}" + (" (moved)" if r["moved"] else ""))
    print("writer granted" if repo.keys.get("wid") else "not granted yet")


def cmd_bootstrap(args):
    from .ids import ckey
    from .index import time_prefix

    repo = _repo(args)
    sels = []
    if args.recent_days:
        since = int(time.time() * 1000) - args.recent_days * 86_400_000
        sels = [Selection("time", time_prefix(t), start=ckey(t, since)) for t in args.type]
    r = repo.bootstrap(HttpFetcher(), full=args.full, selections=sels)
    print(f"anchored at checkpoint {r['checkpoint']}" + (f", {r['entities']} entities" if args.full else ""))


def cmd_recover_writer(args):
    print(_repo(args).recover_writer(HttpFetcher()))


def cmd_retire(args):
    for w in _repo(args).retire_writers():
        print(f"retired writer {b32(w)}")


def cmd_passphrase(args):
    """A new passphrase for this device's keys (COULOMB_PASSPHRASE and
    COULOMB_NEW_PASSPHRASE, or asked on the terminal)."""
    import getpass
    import sys

    from .vault import KDF_FILE

    if not (Path(args.dir) / KDF_FILE).exists():
        raise SystemExit("this device's keys aren't sealed (coulomb seal)")
    old, new = os.environ.get("COULOMB_PASSPHRASE"), os.environ.get("COULOMB_NEW_PASSPHRASE")
    if old is None or new is None:
        if not sys.stdin.isatty():
            raise SystemExit("set COULOMB_PASSPHRASE and COULOMB_NEW_PASSPHRASE, or run in a terminal")
        old = getpass.getpass("Current passphrase: ") if old is None else old
        new = getpass.getpass("New passphrase: ")
        if getpass.getpass("Again: ") != new:
            raise SystemExit("the passphrases differ")
    try:
        change_passphrase(args.dir, old, new)
    except VaultError as e:
        raise SystemExit(str(e)) from None
    print("passphrase changed")


def cmd_seal(args):
    """Seal a device's plaintext keys under a passphrase."""
    if cli_vault(args.dir) is not None:
        print("this device's keys are already sealed")
        return
    Repo.open(args.dir, vault=cli_vault(args.dir, create=True, confirm=True))  # seals on open
    print("sealed: keys.sealed (the passphrase is asked for, or read from COULOMB_PASSPHRASE)")


def cmd_devices(args):
    for d in _repo(args).devices():
        state = "this device" if d["this"] else ("revoked" if not d["active"] else
                                                  "publisher" if d["publisher"] else "writer")
        print(f"{b32(d['wid'])}  {d['label']}  ({state})")


def cmd_revoke_device(args):
    repo = _repo(args)
    repo.pull(HttpFetcher())  # first what it published: its writer ends after that
    repo.revoke_device(unb32(args.wid))
    print("revoked; publish to make it stick", file=sys.stderr)


def _seed(f):
    raw = Path(f).read_bytes()
    return raw if len(raw) == 32 else bytes.fromhex(raw.decode().strip())  # a key file, or the app's hex


def cmd_take_over(args):
    """Recovery: a new controller generation with this device as controller."""
    repo = _repo(args)
    signers = [repo.recovery_signer(_seed(f)) for f in args.key_file]
    new = repo.take_over(signers, repo.keys.get("label") or "device")
    print("this device is now the controller; other devices are cut off after what they published. "
          "Publish to make it stick (to every recovery location too).", file=sys.stderr)
    print("the recovery keys you used are spent; the new ones:", file=sys.stderr)
    _write_recovery(args.dir, new, repo.recovery_policy(new[0].seed), f"recovery-g{repo.authority.gen}")


def cmd_signing(args):
    """Move the identity to another kind of signature (new keys of it)."""
    repo = _repo(args)
    if args.preset is None:
        print(repo.signing or "custom")
        return
    signers = [repo.recovery_signer(_seed(f)) for f in args.key_file]
    new = repo.set_signing(args.preset, signers)
    print(f"signatures are now {args.preset}: this device has new keys, other devices keep theirs until they're "
          "added again. Publish to make it stick (to every recovery location too).", file=sys.stderr)
    print("the recovery keys you used are spent; the new ones:", file=sys.stderr)
    _write_recovery(args.dir, new, repo.recovery_policy(new[0].seed), f"recovery-g{repo.authority.gen}")


def cmd_trim_inbox(args):
    repo = _repo(args)
    print(f"deleted {repo.trim_inbox(make_target(args.out, s3=args.s3), HttpFetcher())} covered files from the inbox")


def main(argv=None):
    p = argparse.ArgumentParser(prog="coulomb")
    p.add_argument("-C", "--dir", default=os.environ.get("COULOMB_DIR", ".coulomb"), help="device state directory")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="create a new identity on this device")
    s.add_argument("--location", action="append", required=True, help="base URL ending in /")
    s.add_argument("--recovery", type=int, default=1)
    s.add_argument("--threshold", type=int, default=1)
    s.add_argument("--recovery-location", action="append",
                   help="a site you control that must also serve a recovery (repeatable)")
    s.add_argument("--location-threshold", type=int, help="how many recovery locations (default: all)")
    s.add_argument("--controller-recovers", action="store_true",
                   help="the controller device may replace itself without the recovery keys")
    s.add_argument("--label", default="primary")
    s.add_argument("--plaintext", action="store_true", help="don't encrypt the keys (development only)")
    s.add_argument("--signing", choices=list(SIGN_PRESETS), default=SIGN_DEFAULT,
                   help="classic: Ed25519; standard (default): Ed25519 + ML-DSA-65 for identity records and "
                        "checkpoints; all: Ed25519 + ML-DSA-65 for everything (about 3.3 KB more per commit)")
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
    s.add_argument("--github", metavar="OWNER/REPO[@BRANCH]",
                   help="GitHub repository branch via the API (token in COULOMB_GITHUB_TOKEN; default branch gh-pages)")
    s.add_argument("--prefix", default="", help="key prefix within the bucket")
    s.add_argument("--notify", action="append", default=[], metavar="URL", help="send a push hint afterwards")
    s.add_argument("--simple", action="store_true",
                   help="mirror files only, no publish round (a single publishing device)")
    s.set_defaults(fn=cmd_publish)

    sub.add_parser("gc", help="drop unreferenced local tree nodes").set_defaults(fn=cmd_gc)
    sub.add_parser("reindex", help="rebuild the SQLite index from the files (no network)").set_defaults(fn=cmd_reindex)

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
    s.add_argument("--inbox", action="append", help="URL this device uploads to (instead of the location)")
    s.add_argument("--plaintext", action="store_true", help="don't encrypt the keys (development only)")
    s.set_defaults(fn=cmd_join)

    for name in ("device-grant", "writer-grant"):
        s = sub.add_parser(name, help="(admin) grant a joining device: writer + publisher" if name == "device-grant"
                           else "alias of device-grant")
        s.add_argument("request")
        s.add_argument("--types", action="append",
                       help="scope: record types (or prefix*) the writer may introduce (no publisher grant)")
        s.add_argument("--allow-delete", action="store_true", help="scope: the writer may delete")
        s.add_argument("--admin", action="store_true", help="(controller) also issue an admin cert")
        s.set_defaults(fn=cmd_device_grant)

    s = sub.add_parser("admin-cert", help="(controller) certify a device key as an admin")
    s.add_argument("request")
    s.set_defaults(fn=cmd_admin_cert)
    s = sub.add_parser("admin-install", help="store an admin cert issued for this device")
    s.add_argument("cert")
    s.set_defaults(fn=cmd_admin_install)
    s = sub.add_parser("admin-revoke", help="(admin) revoke a device key's admin cert")
    s.add_argument("key", help="device key (coulomb whoami)")
    s.add_argument("--keep-publisher", action="store_true")
    s.set_defaults(fn=cmd_admin_revoke)

    sub.add_parser("refresh", help="pick up grants; a shallow device also moves to the latest checkpoint").set_defaults(
        fn=cmd_refresh)

    s = sub.add_parser("bootstrap", help="start this device from the latest checkpoint, not history")
    s.add_argument("--full", action="store_true", help="hold the whole current state (a builder)")
    s.add_argument("--recent-days", type=int, default=0, help="shallow: hold posts of the last N days")
    s.add_argument("--type", action="append", default=["coulomb.microblog.post@1"])
    s.set_defaults(fn=cmd_bootstrap)

    sub.add_parser("recover-writer", help="after losing local state: adopt this writer's published chain").set_defaults(
        fn=cmd_recover_writer)
    sub.add_parser("retire", help="drop fully covered revoked writers from the authority").set_defaults(fn=cmd_retire)

    s = sub.add_parser("trim-inbox", help="delete covered commits/objects from this writer's inbox")
    s.add_argument("out", nargs="?")
    s.add_argument("--s3")
    s.set_defaults(fn=cmd_trim_inbox)

    s = sub.add_parser("seal", help="encrypt this device's keys under a passphrase")
    s.set_defaults(fn=cmd_seal)
    sub.add_parser("passphrase", help="change the passphrase sealing this device's keys").set_defaults(
        fn=cmd_passphrase)
    sub.add_parser("devices", help="this identity's devices").set_defaults(fn=cmd_devices)
    s = sub.add_parser("revoke-device", help="(admin) revoke a lost device: its writer, publisher and admin keys")
    s.add_argument("wid", help="the device's writer id (see `devices`)")
    s.set_defaults(fn=cmd_revoke_device)
    s = sub.add_parser("take-over", help="(recovery) make this device the controller with the recovery key(s)")
    s.add_argument("key_file", nargs="+", help="recovery-*.key files (as many as the threshold)")
    s.set_defaults(fn=cmd_take_over)

    s = sub.add_parser("signing", help="show, or (admin, with the recovery key(s)) change, which signatures "
                                       "the identity's keys make")
    s.add_argument("preset", nargs="?", choices=list(SIGN_PRESETS))
    s.add_argument("key_file", nargs="*", help="recovery-*.key files (as many as the threshold)")
    s.set_defaults(fn=cmd_signing)

    args = p.parse_args(argv)
    try:
        args.fn(args)
    except VaultError as e:
        sys.exit(f"error: {e}")


if __name__ == "__main__":
    main()
