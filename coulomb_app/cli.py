"""coulomb-app: everything the app's pages can do, from a command line or a
script (design C.L.9). It calls the same methods the pages and the
browser's worker call (`@api`), on a device directory of its own.

    coulomb-app methods [--needs CAP]         what can be called (name, needs, summary)
    coulomb-app help METHOD                   its parameters and what it does
    coulomb-app call METHOD [ARG ...]         call it; the result is printed as JSON
    coulomb-app status                        this device: its identities, locked or not
    coulomb-app join CODE|- [--label L] [--wait S]
                                              this device joins an identity with a code
                                              from its Devices page (which can limit what
                                              the device may do)
    coulomb-app export FILE [--archive-passphrase-file F]
    coulomb-app import FILE [--archive-passphrase-file F]
                                              the identity's archive, for a version that
                                              can't read this one (coulomb_app.archive)
    coulomb-app open-account DIR              (a newer version asks: a web account's folder,
                                              its key in hex on stdin, opened into archive
                                              content, CBOR on stdout)

A script or a bot is either an identity of its own (`call create_from_invite`,
`call create`) or one of your devices, perhaps limited (`join`).

Arguments to `call`: `name=text` (a string), `name:=json` (a number, true,
a list...), `name@=FILE` (the file's contents, stripped: `-` is stdin).
Give secrets (a token, a recovery key) with `@=`: arguments are seen by
every process on the machine (`ps`), files and stdin aren't.

What may be called: `--allow` (or COULOMB_ALLOW) lists the kinds of method
allowed (`coulomb_app.api.NEEDS`); by default everything but "secret",
which makes, shows or uses keys and credentials. `--allow all` allows it.

Unlocking: the OS keyring where there is one; else a passphrase from the
file in --passphrase-file or COULOMB_PASSPHRASE_FILE (only you may be able
to read it), or systemd's credential "coulomb-passphrase", or asked on a
terminal. Never from an argument or an environment variable's value.

A change (anything but reading) is published right away (`flush`), unless
--no-publish. Exit status: 0 done, 1 refused or failed, 2 bad usage,
3 locked, 4 not allowed.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import inspect
import json
import os
import socket
import stat
import sys
import time
from pathlib import Path

from .api import NEEDS

DEFAULT_ALLOW = frozenset(NEEDS) - {"secret"}
ALL_NEEDS = frozenset(NEEDS)  # (export and import: asked for by name)
QUIET = frozenset({"read", "read-private"})  # (what never needs publishing)


class Refused(Exception):
    def __init__(self, msg: str, code: int = 1):
        super().__init__(msg)
        self.code = code


def default_dir() -> Path:
    if os.environ.get("COULOMB_HOME"):
        return Path(os.environ["COULOMB_HOME"])
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "coulomb"


def _allowed(text: str | None) -> frozenset[str]:
    if not text:
        return DEFAULT_ALLOW
    got = {t.strip() for t in text.split(",") if t.strip()}
    if "all" in got:
        return frozenset(NEEDS)
    bad = got - set(NEEDS)
    if bad:
        raise Refused(f"--allow: unknown {', '.join(sorted(bad))} (one of: all, {', '.join(NEEDS)})", 2)
    return frozenset(got)


# --- unlocking --------------------------------------------------------------------------------

def _private_file(path: Path) -> str:
    """A secret's file: refused if anyone but its owner may read it."""
    try:
        st = path.stat()
    except OSError as e:
        raise Refused(f"can't read {path}: {e.strerror}", 3) from None
    if os.name == "posix" and st.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise Refused(f"{path} can be read by others: chmod 600 it", 3)
    return path.read_text().strip()


def _passphrase(args) -> str | None:
    named = args.passphrase_file or os.environ.get("COULOMB_PASSPHRASE_FILE")
    if named:
        return _private_file(Path(named))
    creds = os.environ.get("CREDENTIALS_DIRECTORY")  # (systemd LoadCredential=: private to the service)
    if creds and (Path(creds) / "coulomb-passphrase").exists():
        return (Path(creds) / "coulomb-passphrase").read_text().strip()
    return None


def open_client(args, new_ok: bool = False):
    """The device's Client, unlocked (or, `new_ok`, protected by a
    passphrase ready for its first identity)."""
    from .controller import Client
    from .secrets import platform_master

    base = Path(args.dir)
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    pp = _passphrase(args)
    master = None if pp is not None else platform_master(base)
    client = Client(base, master=master)
    if master is not None:
        return client
    if pp is None and sys.stdin.isatty() and sys.stderr.isatty():
        pp = getpass.getpass("Passphrase: ")
    if pp is None:
        raise Refused("locked: give a passphrase file (--passphrase-file, COULOMB_PASSPHRASE_FILE)", 3)
    if client.ids():
        try:
            client.unlock(pp)
        except ValueError as e:
            raise Refused(str(e), 3) from None
    elif new_ok:
        client.set_passphrase(pp)
    else:
        raise Refused(f"no identity on this device ({base}): join one first (coulomb-app join)", 1)
    return client


@contextlib.contextmanager
def device_lock(base: Path, wait_s: float = 60):
    """One call at a time on a device directory (the pages' server or another script may use it)."""
    try:
        import fcntl
    except ImportError:  # (not POSIX: no lock)
        yield
        return
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(base / ".lock", "a") as f:
        until = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > until:
                    raise Refused(f"{base} is busy (another process is using it)") from None
                time.sleep(0.1)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# --- the methods ------------------------------------------------------------------------------

def methods() -> dict:
    """{name: (function on Client, whether it's an identity's)}."""
    from .controller import CLIENT_METHODS, PROFILE_METHODS, Client
    from .profile import Profile

    out = {n: (getattr(Client, n), False) for n in CLIENT_METHODS}
    out.update({n: (getattr(Profile, n), True) for n in PROFILE_METHODS})
    return out


def _params(fn) -> list[inspect.Parameter]:
    return [p for p in inspect.signature(fn).parameters.values() if p.name != "self"]


def _param(p: inspect.Parameter) -> str:
    ann = p.annotation if isinstance(p.annotation, str) else getattr(p.annotation, "__name__", str(p.annotation))
    out = p.name if p.annotation is inspect.Parameter.empty else f"{p.name}: {ann}"
    return out if p.default is inspect.Parameter.empty else f"{out} = {p.default!r}"


def parse_args(fn, items: list[str]) -> dict:
    """`name=text`, `name:=json`, `name@=file` (or `-`: stdin), checked against `fn`'s parameters."""
    names = {p.name for p in _params(fn)}
    out = {}
    for it in items:
        for sep in ("@=", ":=", "="):
            if sep in it:
                name, value = it.split(sep, 1)
                break
        else:
            raise Refused(f"{it!r}: give name=value", 2)
        if name not in names:
            raise Refused(f"no parameter {name!r} (it takes: {', '.join(sorted(names)) or 'nothing'})", 2)
        if sep == ":=":
            try:
                out[name] = json.loads(value)
            except ValueError:
                raise Refused(f"{name}: not JSON: {value!r}", 2) from None
        elif sep == "@=":
            out[name] = sys.stdin.read().strip() if value == "-" else _private_file(Path(value))
        else:
            out[name] = value
    missing = [p.name for p in _params(fn) if p.default is inspect.Parameter.empty and p.name not in out]
    if missing:
        raise Refused(f"missing {', '.join(missing)}", 2)
    return out


def call(client, name: str, kw: dict, allow: frozenset[str], identity: str | None = None,
         publish: bool = True):
    """Call method `name` on `client` (an identity's: `identity`, or the active one) if `allow`ed."""
    table = methods()
    if name not in table:
        raise Refused(f"no method {name!r} (coulomb-app methods)", 2)
    fn, profile = table[name]
    needs = fn.api["needs"]
    if needs not in allow:
        raise Refused(f"{name} needs {needs!r}, which isn't allowed here (--allow)", 4)
    if profile:
        pid = identity or client.overview()["active"]
        if pid is None:
            raise Refused("no identity on this device", 1)
        got = getattr(client, name)(pid, **kw)
    else:
        pid = None
        got = getattr(client, name)(**kw)
    if publish and needs not in QUIET and name != "flush":
        client.flush(pid)
    return got


# --- commands ---------------------------------------------------------------------------------

def cmd_methods(args) -> int:
    for name, (fn, _) in sorted(methods().items()):
        needs = fn.api["needs"]
        if args.needs and needs != args.needs:
            continue
        first = (inspect.getdoc(fn) or "").split("\n")[0]
        print(f"{name:<24} {needs:<13} {first}")
    return 0


def cmd_help(args) -> int:
    table = methods()
    if args.method not in table:
        raise Refused(f"no method {args.method!r}", 2)
    fn, profile = table[args.method]
    params = ", ".join(_param(p) for p in _params(fn) if p.name != "pid")
    print(f"{args.method}({params})\nneeds: {fn.api['needs']} ({NEEDS[fn.api['needs']]})"
          + ("" if profile else "\n(the device's, not one identity's)"))
    doc = inspect.getdoc(fn)
    if doc:
        print("\n" + doc)
    return 0


def cmd_call(args) -> int:
    allow = _allowed(args.allow or os.environ.get("COULOMB_ALLOW"))
    fn, _ = methods().get(args.method, (None, None))
    if fn is None:
        raise Refused(f"no method {args.method!r} (coulomb-app methods)", 2)
    kw = parse_args(fn, args.args)
    with device_lock(Path(args.dir)):
        client = open_client(args)
        got = call(client, args.method, kw, allow, args.identity, publish=not args.no_publish)
    print(json.dumps(got, indent=2, ensure_ascii=False, default=_jsonable))
    return 0


def _archive_passphrase(args, confirm: bool) -> str:
    if args.archive_passphrase_file:
        return _private_file(Path(args.archive_passphrase_file))
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        raise Refused("give the archive's passphrase in a file (--archive-passphrase-file)", 2)
    pp = getpass.getpass("Archive passphrase: ")
    if confirm and getpass.getpass("Again: ") != pp:
        raise Refused("the passphrases differ", 2)
    return pp


def cmd_export(args) -> int:
    import base64

    out = Path(args.file)
    if out.exists():
        raise Refused(f"{out} exists", 2)
    pp = _archive_passphrase(args, confirm=True)
    with device_lock(Path(args.dir)):
        client = open_client(args)
        data = base64.b64decode(call(client, "export_archive", {"passphrase": pp}, ALL_NEEDS, args.identity,
                                     publish=False))
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    print(f"wrote {out} ({len(data)} bytes)")
    return 0


def cmd_import(args) -> int:
    import base64

    data = Path(args.file).read_bytes()
    pp = _archive_passphrase(args, confirm=False)
    with device_lock(Path(args.dir)):
        client = open_client(args)
        got = call(client, "import_archive", {"data": base64.b64encode(data).decode(), "passphrase": pp},
                   ALL_NEEDS, args.identity)
    print(json.dumps(got, indent=2, ensure_ascii=False, default=_jsonable))
    return 0


def cmd_open_account(args) -> int:
    from coulomb.codec import encode

    from .archive import open_folder

    key = bytes.fromhex(sys.stdin.readline().strip())
    sys.stdout.buffer.write(encode(open_folder(Path(args.folder), key)))
    return 0


def cmd_status(args) -> int:
    with device_lock(Path(args.dir)):
        client = open_client(args)
        print(json.dumps(client.overview(), indent=2, ensure_ascii=False, default=_jsonable))
    return 0


def cmd_join(args) -> int:
    code = sys.stdin.read() if args.code == "-" else args.code
    with device_lock(Path(args.dir)):
        client = open_client(args, new_ok=True)
        got = client.join_with_code(code.strip(), args.label)
    print(f"Check that your other device shows: {got['words']}", file=sys.stderr)
    if not got.get("sent"):
        print("Its request didn't go back by itself: paste this on the other device (Devices):", file=sys.stderr)
        print(got["request"])
    if not args.wait:
        print("Then: coulomb-app call check_grant", file=sys.stderr)
        return 0
    until = time.monotonic() + args.wait
    while time.monotonic() < until:
        time.sleep(5)
        with device_lock(Path(args.dir)):
            if open_client(args).check_grant(got["id"]):
                print("Added.", file=sys.stderr)
                return 0
    raise Refused("not approved yet: coulomb-app call check_grant, once it is")


def _jsonable(v):
    import dataclasses

    if dataclasses.is_dataclass(v) and not isinstance(v, type):
        return dataclasses.asdict(v)
    if isinstance(v, bytes):
        return v.hex()
    if isinstance(v, (set, frozenset, tuple)):
        return list(v)
    return str(v)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="coulomb-app", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="\n\n".join(__doc__.split("\n\n")[1:]))
    ap.add_argument("--dir", default=str(default_dir()), help="the device directory (default: %(default)s)")
    ap.add_argument("--identity", help="which identity (default: the active one)")
    ap.add_argument("--passphrase-file", help="a file holding the passphrase (mode 600)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("methods", help="what can be called")
    s.add_argument("--needs", choices=list(NEEDS))
    s.set_defaults(fn=cmd_methods)
    s = sub.add_parser("help", help="one method's parameters and description")
    s.add_argument("method")
    s.set_defaults(fn=cmd_help)
    s = sub.add_parser("call", help="call a method; prints its result as JSON")
    s.add_argument("method")
    s.add_argument("args", nargs="*", help="name=text, name:=json, name@=file")
    s.add_argument("--allow", help="kinds of method allowed, comma separated (default: all but secret)")
    s.add_argument("--no-publish", action="store_true", help="don't publish a change right away")
    s.set_defaults(fn=cmd_call)
    s = sub.add_parser("status", help="this device's identities")
    s.set_defaults(fn=cmd_status)
    s = sub.add_parser("join", help="join an identity with a code from its Devices page")
    s.add_argument("code", help="the code, or - to read it from stdin")
    s.add_argument("--label", default=socket.gethostname(), help="what this device is called there")
    s.add_argument("--wait", type=float, default=0, help="seconds to wait for approval")
    s.set_defaults(fn=cmd_join)
    for name, fn, what in (("export", cmd_export, "write this identity's archive to FILE"),
                           ("import", cmd_import, "make an archive's content again as this identity")):
        s = sub.add_parser(name, help=what)
        s.add_argument("file")
        s.add_argument("--archive-passphrase-file", help="a file holding the archive's passphrase (mode 600)")
        s.set_defaults(fn=fn)
    s = sub.add_parser("open-account", help="(for a newer version) open a web account's folder into archive content")
    s.add_argument("folder")
    s.set_defaults(fn=cmd_open_account)
    args = ap.parse_args(argv)
    try:
        return args.fn(args)
    except Refused as e:
        print(f"coulomb-app: {e}", file=sys.stderr)
        return e.code
    except Exception as e:  # noqa: BLE001 -- a refusal from the app (bad input, offline): said, not a trace
        from .controller import Locked

        print(f"coulomb-app: {e}", file=sys.stderr)
        return 3 if isinstance(e, Locked) else 1


if __name__ == "__main__":
    sys.exit(main())
