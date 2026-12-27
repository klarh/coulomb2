"""Moderation (design C.M): what this server carries, and the record of it.

A server can't change anyone's repository: everything in one is signed by
its owner's devices, and this server never uses an account's keys for
moderation. What it decides is what its own roles carry. The host serves a
site's files; the aggregator, its search and its cache index and keep
copies; the sequencer lists rooms and holds pointers; the web app shows
pages to its signed-in accounts. A decision here is enforced by each of
them.

Decisions, by subject:
  * an object (a post, a message in a room, an image): "withhold", the
    files carrying it aren't served, here or by the aggregator. With
    `preserve`, copies of those files are kept sealed (for evidence; see
    `preserved`) until `keep_days` pass;
  * a hash (sha256 of a file's bytes): "withhold" every identical copy;
  * a room: "withhold", not listed, read or posted to here;
  * an identity: "suspend" (its site here isn't served or written, its
    account can't sign in, nothing of it is carried) or "block" (someone
    elsewhere: nothing of it is carried).
A decision can be lifted. Each one, each lift, each change of staff and
each look at preserved copies is a signed entry of an append-only,
hash-chained log (`log`, `verify_log`).

Staff: identities with a role, granted by the operator (the `owners`, or
the command line, which acts as nobody) or by an admin. "admin": staff,
invites, and everything a moderator does; "moderator": reports and
decisions. An invite made by staff (`invite`) is in the log too: who made
it, for what name, until when (never its code); and so is one taken back
before it's used (`revoke_invite`).

Reports come from anyone (a signed-in account, or a form that needs none):
a kind, a subject, what's wrong, and a contact if they want an answer. A
kind may have a deadline (`kinds`), so the queue can show what's due first.
A report without an account carries its source: a keyed hash of the
address it came from (an IPv6 address by its /64), never the address. A
source is rate limited on its own; staff can delete its open reports at
once and block it from reporting for a while (`purge_source`).

Authors hosted here are told: `notices(iid)`, each decision about their
content, its reason, and whether it's lifted.

Keys, in the namespace "mod": "role/<iid>", "dec/<id>", "o/<oid>",
"h/<sha256>", "r/<room>", "i/<iid>" (the active decisions by subject),
"log/<seq>" and "loghead", "rep/<id>" (and "open": how many are open), "note/<iid>/<id>", "keep/<id>/<n>".
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from collections.abc import Callable

from .codec import decode, encode
from .crypto import SigningKey, verify_struct
from .ids import is_oid, owner_of
from .kv import KV
from .vault import Vault

NS = "mod"
ROLES = ("admin", "moderator")
SUBJECTS = {"object": ("withhold",), "hash": ("withhold",), "room": ("withhold",),
            "identity": ("suspend", "block")}
# Report kinds: what the form offers, and a deadline in hours where there is one. A server's
# terms decide these; these are defaults to start from.
KINDS = {"illegal": None, "child-safety": 24, "intimate-imagery": 48, "copyright": None, "harassment": None,
         "spam": None, "impersonation": None, "other": None, "appeal": None}
REASON_MAX = 2000
NOTE_MAX = 200  # (an invite's: who it's for)
REPORTS_PER_HOUR = 60  # from anyone without an account, together
SOURCE_REPORTS_PER_HOUR = 10  # from one address without an account
SOURCE_BLOCK_DAYS = 30  # (addresses change hands: a block lapses)
KEEP_DAYS = 365


ZERO = bytes(32)
HASHES_MAX = 1000  # (the log's entry hashes in one answer)


class ModerationError(ValueError):
    pass


def _hx(b: bytes) -> str:
    return b.hex()


class Moderation:
    """`owners`: identities with every power (the operator's, from config).
    `on_decision`: called with each decision made or lifted (the roles that
    enforce it: the host works out which files carry it)."""

    def __init__(self, key: SigningKey, kv: KV, clock: Callable[[], int] | None = None, owners=(),
                 kinds: dict | None = None, keep_days: int = KEEP_DAYS):
        self.key, self.kv = key, kv
        self.clock = clock or (lambda: int(time.time() * 1000))
        self.owners = {o for o in owners if isinstance(o, bytes)}
        self.kinds = dict(KINDS if kinds is None else kinds)
        self.keep_days = keep_days
        self.on_decision: list[Callable[[dict, bool], None]] = []
        # (preserved copies: sealed under a key of their own, derived from the server's)
        self._vault = Vault(hmac.new(key.seed, b"coulomb/moderation/keep", hashlib.sha256).digest())
        self._source_key = hmac.new(key.seed, b"coulomb/moderation/source", hashlib.sha256).digest()
        from .limits import Limits

        self.limits = Limits(kv, self.clock, self)  # (accounts' limits: groups and overrides, design C.Q)
        # (iid -> the digest of a self-recovery it's held for (C.P.7), or None: a staff member
        # recovered without their recovery key has no powers until an owner trusts it; the web sets it)
        self.hold = None

    # --- staff ------------------------------------------------------------------------------

    def role(self, iid: bytes | None) -> str | None:
        """"owner", "admin", "moderator" or None."""
        if not isinstance(iid, bytes):
            return None
        r = "owner" if iid in self.owners else (self.kv.getc(NS, "role/" + _hx(iid)) or {}).get("role")
        if r is not None and self.held(iid) is not None:
            return None
        return r

    def held(self, iid: bytes) -> bytes | None:
        """The self-recovery (C.P.7) `iid`'s powers are held for, or None."""
        return self.hold(iid) if self.hold is not None else None

    def trusted_recovery(self, digest: bytes) -> bool:
        return self.kv.getc(NS, "recovery-trust/" + digest.hex()) is not None

    def trust_recovery(self, actor: bytes | None, iid: bytes, reason: str = "") -> None:
        """(An owner, or the operator: `actor` None.) Trust `iid`'s self-recovery for this
        server: their powers are back."""
        if actor is not None and self.role(actor) != "owner":
            raise ModerationError("only owners trust a recovery for the server")
        digest = self.held(iid)
        if digest is None:
            return
        self.kv.putc(NS, "recovery-trust/" + digest.hex(), {"iid": iid, "at": self.clock(), "by": actor})
        self._log(actor, "trust-recovery", {"kind": "identity", "id": iid}, reason)

    def can(self, iid: bytes | None, what: str) -> bool:
        """"moderate" (reports, decisions), "staff" (grant roles), "keep" (open preserved copies),
        "invite" (make and revoke invites to sign up here, as many as they like), "groups" (make and
        change the groups that set accounts' limits, and everyone's), "limits" (put accounts in
        groups; set an account's own limits) (coulomb.limits)."""
        r = self.role(iid)
        if what in ("moderate", "limits"):
            return r in ("owner", "admin", "moderator")
        return r in ("owner", "admin")

    def staff(self) -> list[dict]:
        return [{"iid": o, "role": "owner"} for o in sorted(self.owners)] + \
            [{"iid": r["iid"], "role": r["role"], "since": r["at"]} for _, r in self.kv.scanc(NS, "role/")]

    def grant(self, actor: bytes | None, iid: bytes, role: str | None, note: str = "") -> None:
        """Give `iid` a role (None: take it away). `actor` None: the operator."""
        if actor is not None and not self.can(actor, "staff"):
            raise ModerationError("only admins change who's staff")
        if not isinstance(iid, bytes) or (role is not None and role not in ROLES):
            raise ModerationError(f"a role is one of {', '.join(ROLES)}")
        if iid in self.owners:
            raise ModerationError("an owner's role comes from the server's configuration")
        if role is None:
            if not self.kv.delete(NS, "role/" + _hx(iid)):
                return
        else:
            self.kv.putc(NS, "role/" + _hx(iid), {"iid": iid, "role": role, "at": self.clock()})
        self._log(actor, "grant" if role else "revoke", {"kind": "identity", "id": iid}, note, role=role)

    # --- invites ----------------------------------------------------------------------------

    def invite(self, actor: bytes | None, host, name: str | None, ttl_ms: int, note: str = "",
               groups: list[str] | tuple = ()) -> bytes:
        """A new invite code from `host` (coulomb.host.Host), made by `actor`
        (None: the operator), and the log's entry for it. Owners and admins make
        as many as they like; an account hosted here, as many a month as its
        "invites.month" limit gives it (coulomb.limits). `groups`: limits groups the
        account it makes joins (an invite with more room: staff who set limits only)."""
        note = (note or "").strip()
        if len(note) > NOTE_MAX:
            raise ModerationError(f"a note is at most {NOTE_MAX} characters")
        groups = list(dict.fromkeys(groups or ()))
        if groups:
            if actor is not None and not self.can(actor, "limits"):
                raise ModerationError("only staff make invites that put the account in groups")
            from .limits import EVERYONE, NEW

            if any(g in (EVERYONE, NEW) or self.limits.group(g) is None for g in groups):
                raise ModerationError("there's no such group")
        counted = actor is not None and not self.can(actor, "invite")
        if counted:
            from .limits import LimitError

            if not host.hosts(actor):
                raise ModerationError("only admins make invites")
            if self.limits.value(actor, "invites.month") == 0:
                raise ModerationError("only admins make invites")
            try:
                self.limits.take(actor, "invites.month")
            except LimitError as e:
                raise ModerationError(str(e)) from None
        try:
            code = host.invite(name, ttl_ms, by=actor, note=note or None, groups=groups)
        except ValueError:
            if counted:
                self.limits.give_back(actor, "invites.month")
            raise
        self._log(actor, "invite", {"kind": "invite", "name": name}, note,
                  ref=hashlib.sha256(code).hexdigest()[:16], until=self.clock() + ttl_ms,
                  **({"groups": [self.limits.group(g)["name"] for g in groups]} if groups else {}))
        return code

    def revoke_invite(self, actor: bytes | None, host, ref: str, note: str = "") -> dict:
        """Take back an unused invite (`ref`: from `host.invites()`), made by
        anyone; in the log as `actor`'s. The invite as it was."""
        if actor is not None and not self.can(actor, "invite"):
            raise ModerationError("only admins revoke invites")
        inv = host.revoke_invite(ref)
        if inv is None:
            raise ModerationError("there's no such unused invite (used, expired or revoked)")
        self._log(actor, "uninvite", {"kind": "invite", "name": inv.get("name")}, (note or "").strip()[:NOTE_MAX],
                  ref=ref)
        return inv

    # --- decisions --------------------------------------------------------------------------

    def act(self, actor: bytes | None, action: str, kind: str, subject: bytes, reason: str, *,
            report: str | None = None, preserve: bool = False, site: str | None = None) -> str:
        """Decide; returns the decision's id. `reason` is what the author is
        told (the statement of reasons). `report`: the report it answers."""
        if actor is not None and not self.can(actor, "moderate"):
            raise ModerationError("only moderators decide")
        if action not in SUBJECTS.get(kind, ()):
            raise ModerationError(f"can't {action} {'an' if kind[0] in 'aeiou' else 'a'} {kind}")
        if not _subject_ok(kind, subject):
            raise ModerationError(f"that isn't {'an' if kind[0] in 'aeiou' else 'a'} {kind}")
        if not (isinstance(reason, str) and reason.strip()) or len(reason) > REASON_MAX:
            raise ModerationError("give a reason (it's what the author is told)")
        if preserve and kind not in ("object", "hash"):
            raise ModerationError("only content is preserved")
        key = self._key(kind, subject, action)
        if self.kv.get(NS, key) is not None:
            raise ModerationError("that's decided already")
        did = os.urandom(8).hex()
        now = self.clock()
        d = {"id": did, "action": action, "kind": kind, "subject": subject, "reason": reason.strip(),
             "by": actor, "at": now, "report": report, "preserve": bool(preserve), "lifted": None,
             "owner": _owner(kind, subject), "site": site}
        if preserve:
            d["keep_until"] = now + self.keep_days * 86400_000
        self.kv.putc(NS, "dec/" + did, d)
        self.kv.put(NS, key, did.encode())
        if d["owner"] is not None:
            self.kv.putc(NS, f"note/{_hx(d['owner'])}/{now:015d}{did}", {"decision": did})
        self._log(actor, action, {"kind": kind, "id": subject}, d["reason"], decision=did, report=report,
                  preserve=bool(preserve))
        if report:
            self._resolve(report, "acted", did)
        self._notify(d, True)
        return did

    def lift(self, actor: bytes | None, did: str, reason: str) -> None:
        if actor is not None and not self.can(actor, "moderate"):
            raise ModerationError("only moderators decide")
        d = self.decision(did)
        if d is None or d["lifted"] is not None:
            raise ModerationError("no such decision in force")
        if not (isinstance(reason, str) and reason.strip()):
            raise ModerationError("give a reason")
        d["lifted"] = {"by": actor, "at": self.clock(), "reason": reason.strip()}
        self.kv.putc(NS, "dec/" + did, d)
        self.kv.delete(NS, self._key(d["kind"], d["subject"], d["action"]))
        for o in d.get("also", []):
            if self._active("o/" + _hx(o)) == did:
                self.kv.delete(NS, "o/" + _hx(o))
        self._log(actor, "lift", {"kind": d["kind"], "id": d["subject"]}, reason.strip(), decision=did)
        self._notify(d, False)

    def include(self, did: str, oid: bytes) -> None:
        """Withhold `oid` as part of decision `did` (a post's images: the host
        finds them in its record), unless something else withholds it already."""
        d = self.decision(did)
        if d is None or d["lifted"] is not None or not is_oid(oid):
            return
        if self.kv.add(NS, "o/" + _hx(oid), did.encode()):
            d.setdefault("also", []).append(oid)
            self.kv.putc(NS, "dec/" + did, d)

    def decision(self, did: str) -> dict | None:
        return self.kv.getc(NS, "dec/" + did) if isinstance(did, str) and len(did) == 16 else None

    def decisions(self, active: bool = True, limit: int = 100) -> list[dict]:
        """Newest first."""
        out = [d for _, d in self.kv.scanc(NS, "dec/") if not active or d["lifted"] is None]
        out.sort(key=lambda d: -d["at"])
        return out[:limit]

    def _key(self, kind: str, subject: bytes, action: str) -> str:
        return {"object": "o/", "hash": "h/", "room": "r/"}.get(kind, f"i/{action}/") + _hx(subject)

    def _active(self, key: str) -> str | None:
        v = self.kv.get(NS, key)
        return v.decode() if v is not None else None

    def withheld_object(self, oid: bytes) -> str | None:
        """The decision withholding this object (or suspending or blocking its owner), if any."""
        if not is_oid(oid):
            return None
        return self._active("o/" + _hx(oid)) or self.not_carried(owner_of(oid))

    def withheld_hash(self, digest: bytes) -> str | None:
        return self._active("h/" + _hx(digest))

    def withheld_room(self, room: bytes) -> str | None:
        return self._active("r/" + _hx(room)) or (self.not_carried(owner_of(room)) if is_oid(room) else None)

    def suspended(self, iid: bytes) -> str | None:
        return self._active("i/suspend/" + _hx(iid)) if isinstance(iid, bytes) else None

    def not_carried(self, iid: bytes) -> str | None:
        """Suspended or blocked: nothing of this identity is carried."""
        if not isinstance(iid, bytes):
            return None
        return self._active("i/suspend/" + _hx(iid)) or self._active("i/block/" + _hx(iid))

    def objects_withheld(self) -> set[bytes]:
        return {bytes.fromhex(k[2:]) for k, _ in self.kv.scan(NS, "o/")}

    def identities_not_carried(self) -> set[bytes]:
        return {bytes.fromhex(k.rsplit("/", 1)[1]) for k, _ in self.kv.scan(NS, "i/")}

    def _notify(self, d: dict, on: bool):
        for f in list(self.on_decision):
            f(d, on)

    # --- notices to authors -----------------------------------------------------------------

    def notices(self, iid: bytes, limit: int = 50) -> list[dict]:
        """Decisions about this identity's content, newest first."""
        out = []
        for _, n in self.kv.scanc(NS, f"note/{_hx(iid)}/"):
            d = self.decision(n["decision"])
            if d is not None:
                out.append({k: d[k] for k in ("id", "action", "kind", "subject", "reason", "at", "lifted")})
        out.sort(key=lambda d: -d["at"])
        return out[:limit]

    # --- preserved copies -------------------------------------------------------------------

    def keep(self, did: str, path: str, data: bytes) -> None:
        """Keep a sealed copy of a file carrying a preserved decision's subject."""
        d = self.decision(did)
        if d is None or not d.get("preserve"):
            return
        ttl = max(1, d["keep_until"] - self.clock())
        n = self.kv.count(NS, f"keep/{did}/")
        self.kv.put(NS, f"keep/{did}/{n:06d}", self._vault.seal(encode({"path": path, "data": data}),
                                                                did.encode()), ttl)

    def preserved(self, actor: bytes | None, did: str) -> list[dict]:
        """[{"path", "data"}] kept for a decision (owners and admins; each look is logged)."""
        if actor is not None and not self.can(actor, "keep"):
            raise ModerationError("only admins open preserved copies")
        out = [decode(self._vault.unseal(v, did.encode())) for _, v in self.kv.scan(NS, f"keep/{did}/")]
        self._log(actor, "open-preserved", {"kind": "decision", "id": did.encode()}, "", decision=did, n=len(out))
        return out

    # --- reports ----------------------------------------------------------------------------

    def source_of(self, address: str | None) -> str | None:
        """The keyed hash a report's address is kept as (an IPv6 address by its /64)."""
        import ipaddress

        if not address:
            return None
        try:
            ip = ipaddress.ip_address(address.strip())
        except ValueError:
            return None
        if ip.version == 6 and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped  # (an IPv4 client on an IPv6 socket)
        if ip.version == 6:
            net = ipaddress.ip_network(f"{ip}/64", strict=False).network_address.packed
        else:
            net = ip.packed
        return hmac.new(self._source_key, net, hashlib.sha256).hexdigest()[:32]

    def report(self, kind: str, subject: dict, text: str, reporter: bytes | None = None,
               contact: str | None = None, address: str | None = None) -> str:
        """A report: `subject` {"kind": "object"|"identity"|"room"|"url", "id"
        (bytes) or "url" (str)}. Rate limited for those without an account,
        together and by `address` (where it came from: see `source_of`)."""
        if kind not in self.kinds:
            raise ModerationError("unknown kind of report")
        if not (isinstance(text, str) and text.strip()) or len(text) > REASON_MAX:
            raise ModerationError("say what's wrong")
        if not _report_subject_ok(subject):
            raise ModerationError("what is it about? (a link to it)")
        if contact is not None and (not isinstance(contact, str) or len(contact) > 200):
            raise ModerationError("bad contact")
        now = self.clock()
        source = self.source_of(address) if reporter is None else None
        if reporter is None:
            if source is not None and self.kv.get(NS, "srcblock/" + source) is not None:
                raise ModerationError("reports from here aren't taken")
            recent = [t for t in self.kv.getc(NS, "anon", []) if now - t < 3600_000]
            mine = [t for t in self.kv.getc(NS, "src/" + source, []) if now - t < 3600_000] if source else []
            if len(recent) >= REPORTS_PER_HOUR or len(mine) >= SOURCE_REPORTS_PER_HOUR:
                raise ModerationError("too many reports just now; try again later")
            self.kv.putc(NS, "anon", [*recent, now])
            if source is not None:
                self.kv.putc(NS, "src/" + source, [*mine, now], 3600_000)
        rid = f"{now:015d}" + os.urandom(4).hex()
        due = self.kinds[kind]
        self.kv.putc(NS, "rep/" + rid, {"id": rid, "kind": kind, "subject": subject, "text": text.strip(),
                                        "reporter": reporter, "source": source, "contact": contact or None,
                                        "at": now,
                                        "due": now + due * 3600_000 if due else None,
                                        "status": "open", "outcome": None})
        self._opened(1)
        return rid

    def open_count(self) -> int:
        """How many reports are open: kept as they're filed and decided, not counted each time."""
        while True:
            raw = self.kv.get(NS, "open")
            if raw is not None:
                return int(raw)
            n = sum(1 for _, r in self.kv.scanc(NS, "rep/") if r["status"] == "open")
            if self.kv.add(NS, "open", str(n).encode()):  # (the first time, or after a restore)
                return n

    def _opened(self, d: int) -> None:
        """After a report's write: `d` more open (or fewer). Several processes: compared and swapped."""
        while True:
            raw = self.kv.get(NS, "open")
            if raw is None:
                self.open_count()  # (counted from the reports, this one's change included)
                return
            if self.kv.cas(NS, "open", str(max(0, int(raw) + d)).encode(), raw):
                return

    def reports(self, status: str | None = "open", limit: int = 100) -> list[dict]:
        """Due first, then oldest first."""
        out = [r for _, r in self.kv.scanc(NS, "rep/") if status is None or r["status"] == status]
        out.sort(key=lambda r: (r["due"] is None, r["due"] or 0, r["at"]))
        return out[:limit]

    def from_source(self, source: str) -> int:
        """Open reports from a source."""
        return sum(1 for r in self.reports(limit=1_000_000) if r.get("source") == source)

    def purge_source(self, actor: bytes | None, source: str, reason: str = "", block: bool = False,
                     days: int = SOURCE_BLOCK_DAYS) -> int:
        """Delete a source's open reports (how many); `block`: and take none from it for `days`."""
        if actor is not None and not self.can(actor, "moderate"):
            raise ModerationError("only moderators handle reports")
        if not (isinstance(source, str) and len(source) == 32):
            raise ModerationError("no such source")
        gone = [r["id"] for r in self.reports(limit=1_000_000) if r.get("source") == source]
        for rid in gone:
            self.kv.delete(NS, "rep/" + rid)
        if gone:
            self._opened(-len(gone))
        self._log(actor, "purge-source", {"kind": "source", "id": bytes.fromhex(source)}, reason, n=len(gone))
        if block:
            until = self.clock() + days * 86400_000
            self.kv.putc(NS, "srcblock/" + source, {"source": source, "at": self.clock(), "by": actor,
                                                    "reason": reason, "until": until}, days * 86400_000)
            self._log(actor, "block-source", {"kind": "source", "id": bytes.fromhex(source)}, reason, days=days)
        return len(gone)

    def unblock_source(self, actor: bytes | None, source: str, reason: str = "") -> None:
        if actor is not None and not self.can(actor, "moderate"):
            raise ModerationError("only moderators handle reports")
        if not (isinstance(source, str) and self.kv.delete(NS, "srcblock/" + source)):
            raise ModerationError("that source isn't blocked")
        self._log(actor, "unblock-source", {"kind": "source", "id": bytes.fromhex(source)}, reason)

    def blocked_sources(self) -> list[dict]:
        return sorted((b for _, b in self.kv.scanc(NS, "srcblock/")), key=lambda b: -b["at"])

    def get_report(self, rid: str) -> dict | None:
        return self.kv.getc(NS, "rep/" + rid) if isinstance(rid, str) else None

    def dismiss(self, actor: bytes | None, rid: str, note: str) -> None:
        if actor is not None and not self.can(actor, "moderate"):
            raise ModerationError("only moderators handle reports")
        if self.get_report(rid) is None:
            raise ModerationError("no such report")
        self._resolve(rid, "dismissed", None, note)
        self._log(actor, "dismiss", {"kind": "report", "id": rid.encode()}, note or "", report=rid)

    def _resolve(self, rid: str, status: str, did: str | None, note: str = ""):
        r = self.get_report(rid)
        if r is not None:
            was = r["status"]
            r.update(status=status, outcome={"decision": did, "note": note, "at": self.clock()})
            self.kv.putc(NS, "rep/" + rid, r)
            if (was == "open") != (status == "open"):
                self._opened(-1 if was == "open" else 1)

    # --- the log ----------------------------------------------------------------------------

    def _log(self, actor: bytes | None, what: str, subject: dict, reason: str, **extra) -> None:
        """Append a signed entry, chained to the one before (claimed with `add`,
        so two processes can't both write the same place)."""
        for _ in range(100):
            head = self.kv.getc(NS, "loghead") or {"seq": 0, "hash": bytes(32)}
            body = {"seq": head["seq"] + 1, "at": self.clock(), "by": actor, "what": what, "subject": subject,
                    "reason": reason, "prev": head["hash"],
                    **{k: v for k, v in extra.items() if v is not None}}
            entry = self.key.sign_struct("moderation-log", body)
            if self.kv.addc(NS, f"log/{body['seq']:012d}", entry):
                h = hashlib.sha256(encode(entry)).digest()
                acc = head.get("acc") if "acc" in head or head["seq"] == 0 else self._acc_upto(head["seq"])
                self.kv.putc(NS, "loghead", {"seq": body["seq"], "hash": h, "acc": accumulate(acc or ZERO, h)})
                self._index_entry(entry)
                return
        raise ModerationError("the log is busy; try again")

    def _about(self, e: dict) -> set[str]:
        """What a log entry is about (hex ids): its subject, and for an entry
        on a decision or a report, what that decision or report is about."""
        out = set()
        s = e.get("subject") or {}
        if s.get("kind") in ("object", "room", "identity", "hash", "group") and isinstance(s.get("id"), bytes):
            out.add(s["id"].hex())
        d = self.decision(e["decision"]) if e.get("decision") else None
        if d is not None and isinstance(d.get("subject"), bytes):
            out.add(d["subject"].hex())
        r = self.get_report(e["report"]) if e.get("what") == "dismiss" and e.get("report") else None
        if r is not None and isinstance(r["subject"].get("id"), bytes):
            out.add(r["subject"]["id"].hex())
        return out

    def _index_entry(self, e: dict) -> None:
        for a in self._about(e):
            self.kv.putc(NS, f"about/{a}/{e['seq']:012d}", 1)

    def index_log(self) -> int:
        """Index every entry by what it's about (entries written before there was an index)."""
        n = 0
        for _, e in self.kv.scanc(NS, "log/"):
            self._index_entry(e)
            n += 1
        return n

    def log_about(self, subject: bytes, limit: int = 200) -> list[dict]:
        """The entries about a post, a room, an account or a file, newest first."""
        keys = [k for k, _ in self.kv.scanc(NS, f"about/{subject.hex()}/")]
        out = [self.kv.getc(NS, "log/" + k.rsplit("/", 1)[1]) for k in keys[-limit:]]
        return list(reversed([e for e in out if e is not None]))

    def log(self, after: int = 0, limit: int = 100, newest: bool = False) -> list[dict]:
        """Entries after seq `after`, oldest first (`newest`: the last `limit`, newest first)."""
        if newest:
            head = (self.kv.getc(NS, "loghead") or {"seq": 0})["seq"]
            after = max(0, head - limit)
            return list(reversed([e for _, e in self.kv.scanc(NS, "log/", after=f"log/{after:012d}", limit=limit)]))
        return [e for _, e in self.kv.scanc(NS, "log/", after=f"log/{after:012d}", limit=limit)]

    # --- the head others keep (design: the moderation log) --------------------------------------------------

    def _acc_upto(self, seq: int) -> bytes:
        """The accumulator after entry `seq`, from the entries (a log from before it was kept)."""
        acc = ZERO
        for _, e in self.kv.scanc(NS, "log/", limit=seq):
            acc = accumulate(acc, hashlib.sha256(encode(e)).digest())
        return acc

    def head(self) -> dict:
        """The log's head as anyone may keep it: {"seq", "acc", "at", "sig"}, signed (domain
        `moderation-head`). `acc` folds in every entry's hash in turn, so a later head shows it
        extends this one from the hashes between (`hashes`), without the entries themselves; a
        log rewritten before `seq` can't, and two heads at one seq are proof of it."""
        cur = self.kv.getc(NS, "loghead") or {"seq": 0}
        kept = self.kv.getc(NS, "headsig")
        if kept is not None and kept["seq"] == cur["seq"]:
            return kept
        acc = cur.get("acc") or (self._acc_upto(cur["seq"]) if cur["seq"] else ZERO)
        signed = self.key.sign_struct("moderation-head", {"seq": cur["seq"], "acc": acc, "at": self.clock()})
        self.kv.putc(NS, "headsig", signed)
        return signed

    def hashes(self, after: int, limit: int = HASHES_MAX) -> list[bytes]:
        """The hashes of entries after seq `after`, in order (what nobody but staff may read
        stays in the entries: a hash shows nothing of them)."""
        limit = max(0, min(limit, HASHES_MAX))
        return [hashlib.sha256(encode(e)).digest()
                for _, e in self.kv.scanc(NS, "log/", after=f"log/{after:012d}", limit=limit)]

    def verify_log(self) -> tuple[bool, int]:
        """(whether every entry is signed by this server and chained to the one
        before, unbroken from the first; how many entries)."""
        prev, acc, n = bytes(32), ZERO, 0
        for _, e in self.kv.scanc(NS, "log/"):
            n += 1
            if e.get("seq") != n or e.get("prev") != prev or not verify_struct(self.key.public, "moderation-log", e):
                return False, n
            prev = hashlib.sha256(encode(e)).digest()
            acc = accumulate(acc, prev)
        head = self.kv.getc(NS, "loghead") or {"seq": 0, "hash": bytes(32)}
        signed = self.kv.getc(NS, "headsig")  # (the last head handed out: what others may hold)
        return (head["seq"] == n and head["hash"] == prev and head.get("acc", acc) == acc
                and (signed is None or signed["seq"] != n or signed["acc"] == acc)), n


def accumulate(acc: bytes, entry_hash: bytes) -> bytes:
    """The accumulator after one more entry."""
    return hashlib.sha256(b"coulomb-moderation-acc\0" + acc + entry_hash).digest()


def check_head(key: bytes, new: dict, kept: dict | None, hashes: Callable[[int], list[bytes]]) -> dict:
    """Check a server's new log head (`head`) against the one kept from before, fetching the
    hashes between with `hashes(after)`; returns the head to keep. Raises ModerationError when
    it isn't signed by `key`, goes backwards, or doesn't extend the one kept (the log was
    rewritten): then `kept` and `new`, both signed, are the evidence."""
    for h in (new, kept):
        if h is not None and not (isinstance(h.get("seq"), int) and isinstance(h.get("acc"), bytes)
                                  and verify_struct(key, "moderation-head", h)):
            raise ModerationError("that head isn't signed by this server")
    if kept is None:
        return new
    if new["seq"] < kept["seq"]:
        raise ModerationError(f"the log went back from {kept['seq']} entries to {new['seq']}")
    acc, seq = kept["acc"], kept["seq"]
    while seq < new["seq"]:
        got = hashes(seq)[:new["seq"] - seq]
        if not got or not all(isinstance(x, bytes) and len(x) == 32 for x in got):
            raise ModerationError(f"no hashes after entry {seq}")
        for x in got:
            acc = accumulate(acc, x)
        seq += len(got)
    if acc != new["acc"]:
        raise ModerationError(f"the log was rewritten: its head at {new['seq']} doesn't extend the one at "
                              f"{kept['seq']}")
    return new


def parse_subject(text: str, host=None) -> tuple[str, bytes]:
    """("object"|"identity"|"hash", id) from what staff paste: an object's or
    identity's text form, a sha256 in hex, or a link to a post, a person or
    a site (a site on this server's `host`: its owner)."""
    import re
    import urllib.parse

    from .ids import IdError, parse_identity, parse_object

    t = urllib.parse.unquote((text or "").strip())
    if re.fullmatch(r"[0-9a-f]{64}", t):
        return "hash", bytes.fromhex(t)
    try:
        m = re.search(r"c1o[a-z2-7]+\.[a-z2-7]+", t)
        if m:
            return "object", parse_object(m.group(0))
        m = re.search(r"c1i[a-z2-7]+", t)
        if m:
            return "identity", parse_identity(m.group(0))
    except (IdError, ValueError):
        pass
    if host is not None:
        for s in host.sites():
            if t.rstrip("/") + "/" == host.site_url(s["name"]) or t.startswith(host.site_url(s["name"])):
                return "identity", s["iid"]
    raise ModerationError("not a post, person, site or hash this server knows")


def _subject_ok(kind: str, subject) -> bool:
    if kind in ("object", "room"):
        return is_oid(subject)
    if kind == "hash":
        return isinstance(subject, bytes) and len(subject) == 32
    return isinstance(subject, bytes) and 8 <= len(subject) <= 80  # an identity id


def _owner(kind: str, subject: bytes) -> bytes | None:
    if kind in ("object", "room"):
        return owner_of(subject)
    return subject if kind == "identity" else None


def _report_subject_ok(s) -> bool:
    if not isinstance(s, dict):
        return False
    if s.get("kind") == "url":
        return isinstance(s.get("url"), str) and 0 < len(s["url"]) <= 500
    if s.get("kind") == "decision":  # (an appeal)
        return isinstance(s.get("decision"), str) and len(s["decision"]) == 16
    return s.get("kind") in ("object", "identity", "room") and isinstance(s.get("id"), bytes) and len(s["id"]) <= 80
