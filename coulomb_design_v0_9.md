# Coulomb: Authenticated Synchronization and Incremental Derivation
**Implementation-oriented working design · v0.9 · November 2026**
**Status:** v0.8 architecture plus a concrete *v1-prototype* specification, implemented through M5 (see Appendix C): wire formats, schemas, authenticated map, derivation engine, layout, and a Python implementation plan. Wire-format changes require a version bump. The current format is v3: hashing and signing domains are unchanged (`coulomb/v1`, plus `retired`). The checkpoint rules are `coulomb.mine@3` / `coulomb.full@3`: compact archive entries and core indexes that carry each entity's entry (§5, §II.9). Since @3, fold precedence is `(at, op_id)`, so an entry folds with later ops on its own (§4, C.S). Writer grants gain an optional `inbox` and `scope`, and the authority gains `retired` (§II.5). v4 adds multi-device builders (C.D): every device is a writer *and* a publisher. Admin certificates let any admin device sign authority updates (§3, §II.5: `admin` domain, envelope `admin`, authority `revoked`). Checkpoint files are content-addressed (`views/<v>/cp/<d>.cbor`), so parallel pushes never overwrite each other's checkpoints (§II.10, §II.11). Vectors are in `tests/vectors/v4.json`.
**Replaces:** v0.8 (kept alongside for reference). Changes from v0.8 are listed in Appendix A.

Part I restates the architecture (normative intent). Part II is the concrete v1 prototype spec (normative bytes). Part III is the implementation plan. Where Part II makes a concrete choice, it wins over looser wording in Part I.

---

# Part I — Architecture

## 0. Purpose and thesis

Coulomb is a **decentralized, static-hostable, hash-labeled synchronization and incremental build platform**. Identities authorize independently publishing device writers. Writers append signed commits introducing object and operation references. Repositories explicitly choose external sources to incorporate and retain the original sources' provenance. Authorized builders publish signed current-state checkpoints and derived indexes, so clients can selectively synchronize content *without downloading every intermediate commit*. A single incremental engine derives archive maps, indexes, delta packs, feeds, HTML, and other views.

> **Authenticate publication; synchronize selected state; derive everything else.**

Microblogging is the initial use case, but the core must also support discussions attached to URLs, bookmarks, photos, notifications, arbitrary records, and other applications. A static HTTP repository is a complete Stage 0 deployment; push services, mirrors, grouped transfers, and remote query services are optional accelerators.

### Scope and non-goals

**Required goals:**
- Persistent identities independent of everyday signing devices, recoverable after device loss/compromise.
- A current identity envelope verifiable from **one fetch with fixed-depth cryptographic checks** against an already-known identity ID; no linear replay of authority history.
- Independent device-writer logs; no global consensus or per-post multi-device coordination.
- Owner-scoped, hash-algorithm-qualified stable IDs and one deterministic CBOR structured format.
- Selective, verifiable pulls of current content, including a subset of another user's replies.
- Explicit, non-transitive source subscriptions; retain origin identity and proofs when importing/mirroring.
- Authenticated tombstones and best-effort **real payload deletion**, without changing stable IDs.
- One incremental build system; query-shaped invalidations, retractions, and strict no-op outputs.
- Static-site output, derived delta/index packs, optional hosted acceleration.

**Not goals:** global discovery of users/repositories, global consensus, mandatory SQL/CRDT framework, a standard execution language for third-party build rules, obligatory retrieval of referenced parents, permanent historical payload storage, cryptographic proof that no newer identity state exists, forcing external mirrors to erase data, confidentiality (v1 is public data only).

### Canonical versus derived

```
identity genesis + signed current authority
                |
         independent writers
                |
     signed commits (inline ops, refs only)
                |
    authenticated introduced operations
                |
    current-state derivation -------- explicit external sources
                |                             |
       own "mine" archive root          imported source proofs
                |                             |
                +-------------+---------------+
                              |
                   incremental derive
                   /     |       |      \
                indexes packs   heads   HTML/feeds
```

**Security boundary:** commits authenticate introduced operations; an authorized *checkpoint publisher* additionally asserts the covered writer frontier and current archive/index roots. A selective client accepting a signed checkpoint trusts the publisher's coverage/completeness assertion rather than replaying writer history. A Merkle proof proves membership in the *signed root*, not the honest computation of that root.

## 1. The four conceptual operations

```python
authorize(identity, authority_update)       # keys, writers, publishers, locations
commit(writer, ops)                         # immutable signed per-writer introduction
sync(source, selection, known_state)        # verify changed/selected source state
derive(rule, inputs, previous_state=None)   # archive, indexes, packs, heads, pages
```

These are not mandatory network RPCs. `authorize`, `commit`, and `derive` are local publication operations; static HTTP suffices for `sync`.

Only three structures are **trust-bearing**: identity authority, signed writer commits, and signed checkpoints. Everything else (source policy, indexes, pages, packs) is derived or locally chosen, and is verified *against* a trust-bearing structure.

## 2. Data model in one page

| Concept | What it is | Named by |
|---|---|---|
| **Identity** | genesis + current controller + current authority state | `IdentityId` = hash of genesis |
| **Writer** | one device's signing key and append-only commit chain | `WriterId` (16 random bytes, granted by authority) |
| **Commit** | signed, sequenced batch of ops from one writer | `(writer, seq)`; content digest |
| **Op** | `create` / `edit` / `delete`, inline in a commit, *no plaintext* | `ObjectId` of kind `op` |
| **Entity** | an application thing with a stable ID (post, profile, bookmark…) | `ObjectId` of its **original record** (content-addressed) |
| **Payload** | the current value of an entity: a CBOR record (erasable) | `ObjectId` of kind `record` |
| **Blob** | opaque bytes embedded by a record (image…) (erasable) | `ObjectId` of kind `blob` |
| **Archive** | authenticated map: entity → live(value) / deleted | root digest |
| **Index** | authenticated map: ordered key → small value, derived from live entities | root digest |
| **Checkpoint** | publisher-signed statement: view name, covered frontier, set of roots | content digest; per-view `seq` |

Entities are what applications see. Ops are the authenticated history (they survive deletion because they contain only references). Payloads and blobs are the erasable content.

## 3. Identity and constant-depth verification

An immutable `IdentityGenesis` holds a nonce, recovery public keys + threshold, the generation-0 controller key, and initial canonical locations. Its tagged digest names the identity. Recovery keys are higher-trust and normally offline; the controller is replaceable; device-writer keys are independent.

Each canonical location serves a self-contained **identity envelope** = `{genesis, controller_cert, authority}`. Verification given an expected `IdentityId` (exact algorithm in §II.5):

1. hash the embedded genesis, compare to the expected ID;
2. controller: generation 0 is named by genesis; generation *g* ≥ 1 needs a `ControllerCert` signed by ≥ threshold recovery keys;
3. verify the controller's signature over the `AuthorityState`;
4. check identity/generation consistency, and monotonicity against locally remembered `(generation, revision, digest)`.

This is **constant-depth in the number of historical authority changes**; envelope size grows with writers/locations but not with history.

Freshness limits (unchanged from v0.8): an untrusted host can replay an old valid envelope; clients remember the highest `(generation, revision)` seen per identity and flag same-`(generation, revision)`-different-digest as a **conflict** (freeze, require higher authority). A new URL can present a self-consistent identity, but binding it to a person requires out-of-band trust or deliberate TOFU. If all canonical locations disappear, the ID alone cannot rediscover a new one.

**Authority policy:** an *authority signer* grants device writers (key, capabilities) and checkpoint publishers (key, view scopes). It revokes a writer by naming an **exact terminal commit** `(seq, digest)` (or `none` to reject all commits). The authority signer is the controller, or an **admin**: a device key holding an `AdminCert` that the controller of the current generation signed (§II.5). The envelope carries the signer's cert, so verification stays fixed-depth: genesis, then controller cert, then admin cert, then authority. This is exactly one level. Admins cannot issue admin certs, so there are no delegation chains.

- The controller only issues admin certs and can stay offline, like the recovery keys. Everyday administration happens on any admin device: adding a phone, revoking a lost laptop, changing locations.
- An admin is revoked by listing its key in the authority's `revoked` set, which any authority signer may do.
- Within a generation `revoked` only grows. A client rejects an authority signed by a key it has seen revoked, and one whose `revoked` set omits such a key. A revoked admin therefore can't un-revoke itself towards clients that saw the revocation; first contact is the usual limit (below).
- A compromised admin can revoke the other admins: that is denial of service, not takeover. The fix is a generation bump with the recovery keys, which voids every admin cert of the old generation.
- Recovery-key rotation is a later extension.

## 4. Writers, commits and operations

Each writer has its own signed append-only chain: `seq` starts at 1, `prev` is the digest of the previous commit. `seq`/`prev` order events **within one writer only**. Distinct writers merge by union of accepted ops.

Ops are carried **inline** in commits (they are tiny and contain no plaintext). An op's `ObjectId` is computed as if it were a standalone object of kind `op`, so ops are individually addressable.

```
create(value, at)             -> entity ID := value  (the record's own ObjectId)
edit(entity, value, at)
delete(entity, at)
```

Creating is one action: the client writes the record and a commit whose `create` op names it. The entity *is* the record: a reply links to the hash of the post's content. `create` exists only to carry the signed timestamp that the fold uses for ordering. That way, ordering never depends on payload bytes that may later be erased. After an edit, the entity ID still names the original content, while the archive maps it to the current value's hash. After a delete it names a tombstone. (IDs are derived from content once, then serve as stable names.)

Identical record bytes from the same owner are the same entity. A second `create` of the same record is a no-op duplicate (the earliest `at` counts as `created_at`). Intentional reposts of identical text therefore need a different `nonce` in the record.

**Current-state fold** for one entity (pure, order-independent):
- The entity exists iff some accepted `create` names it (duplicates: minimum precedence is the creation).
- If any accepted `delete` for it exists → **deleted** (terminal; nothing resurrects; reposting makes a new ID). The reported `delete` is the minimum by precedence.
- Otherwise **live**, with value = the value of the max-precedence op among all creates and edits (creates of one entity share its value), and `created_at` = the minimum create `at`.
- `precedence = (at, op_id)` — a display convention, *not* causal order or authorization. Applications needing stronger ordering override it. (Rule @3; @2 also compared the writer id, which archive entries don't carry.)
- An `edit`/`delete` whose entity's `create` is unseen is retained but has no effect (except `delete`, which yields a tombstone entry so the deletion is never "forgotten"). A builder never *covers* such an edit (the writer's coverage stays below it until the create is covered).
- Consequence: an archive entry is a **sufficient statistic** of the ops it covers. `fold(all ops) = fold(ops above a checkpoint frontier, base = that checkpoint's entry)`, so a device can start from a signed checkpoint instead of history (C.S).
- Ops may only target entities and values owned by the committing identity.

A stolen writer signing two different commits at the same `seq` is **fork/equivocation**: retain both as evidence, stop accepting the writer past the fork point, and wait for the controller to set a terminal commit or retire it. Acceptance uses writer ancestry and authority, never claimed timestamps.

## 5. Stable IDs, tombstones, archive roots, and physical deletion

An ID is *derived* once from bytes and is thereafter a **stable name**. Deletion does not require keeping those bytes. The current signed archive map, not the ID, says whether an entity is live, edited, or deleted.

```python
ArchiveEntry = {"s": "live", "v": value_id, "c": created_at, "m": modified_at, "op": winning_op}
             | {"s": "del",  "op": delete_op, "d": deleted_at}
Archive: EntityId -> ArchiveEntry           # authenticated ordered map (§II.7)
```

On the wire (rule `@2`) every id in an entry belongs to the entity's owner, so only the 33-byte digests are stored, and default values are omitted. Each state has exactly one encoding, and a non-canonical one is rejected:

```python
WireEntry = {"c": created_at, "op": op_digest, ? "m": modified_at /* only if != c */, ? "v": value_digest /* only if != entity */}
          | {"d": deleted_at, "op": op_digest}
          (+ "src": checkpoint_digest on imported entities in a full view)
```

An unedited entry is 42 bytes; under rule `@1`, which stored full ids, it was about 170.

Deleting changes the entry, hence the **archive root**, while the ID stays. Edits change `v`; the client validates payload bytes against `v`, never against the entity ID.

A fetch result is exactly one of:
- **Live:** authenticated entry + payload bytes matching `v`.
- **Deleted:** authenticated tombstone under a verified checkpoint.
- **Unavailable:** entry is live but bytes missing / HTTP error / proof failure. **Never infer deletion from a 404.**
- **Absent:** verified non-membership in a covered map.
- **NotCovered:** no verified checkpoint covers the question.

**Erasure:** after a tombstone checkpoint is published, the owner removes unreachable payloads and blobs (anything not reachable from a live entity's current value) from object URLs, generated HTML, packs, and plaintext-bearing index values. Packs containing erased bytes are discarded and repacked under new digests, never mutated. Commits remain verifiable because they sign references only.

**Confirmation attacks:** a deleted payload's digest stays public in ops. Low-entropy content ("yes") could be confirmed by guessing. Records therefore SHOULD carry a random 16-byte `nonce`; the reference client always adds one.

**Consequences:** full replay of historical application state may be impossible after erasure; cold-start clients use checkpoints. Mirrors and previously-synced clients can keep old content; Coulomb cannot force global erasure.

## 6. Named views and checkpoints

Standard view names:
- **`mine`** — the owner's accepted writer publications only.
- **`full`** — `mine` plus explicitly incorporated external sources, under the owner's stated source policy.
- Others are application-defined.

A **checkpoint** binds: owner, view name, rule ID, authority it was signed under, **input frontier** (every writer with the seq covered, plus source checkpoints for imported views), a **map of output roots** (archive + each index), per-view `seq`, `prev`, signer, signature. One signature covers all roots of a view so archive and indexes are mutually consistent.

The frontier states *what input was covered*; roots state *what resulted*. Advancing the frontier with irrelevant ops may leave roots unchanged, and derived artifacts must not be rewritten (strict no-op). A checkpoint may lag writers; it must never claim coverage it doesn't have. Writers absent from the frontier are **not covered**.

**Several publishers per view** (C.D). Any device holding a publisher grant may extend a view's checkpoint chain. It does so with *pull-bump-push*: read the live head, fold everything it covers plus every newer commit, then sign `seq = head.seq + 1` and `prev = head`. Two devices that push in parallel produce **siblings**: two checkpoints with the same `seq` and `prev`. Only the head pointer is contended, because checkpoint files are content-addressed. A client that has accepted one sibling treats the other as *not newer*, not as a conflict. The chain continues from whichever head survived. Because the fold is a join over op sets (§4), merging a sibling's state needs no history.

`full` signed by Alice authenticates *what Alice's repository contains*, **not** that Alice authored Bob's posts. Imported entries carry provenance (Bob's checkpoint digest), and Alice retains/serves Bob's evidence.

## 7. Selective and bulk synchronization

**History catch-up** (replicas/auditors and the owner's own builder): fetch missing commits per writer (or commit-range packs); verify grants, signatures, chain links, terminals.

**Selective current-state sync**: e.g. *only Bob's replies to Alice's posts.* Alice verifies Bob's identity envelope and current `mine` checkpoint, then walks Bob's `links` index over the key range `("reply", Alice)` fetching only tree nodes that changed since her last verified root, then fetches archive entries and payloads for the matched entities. Completeness of the range is provable from the tree structure (§II.7); correctness of the index itself is delegated to Bob's authorized publisher.

If an index for a predicate does not exist, fall back explicitly (fetch more, lower-trust result, or report incomplete). Arbitrary predicates are not efficiently selectable.

**Deltas and packs are derivations.** Because maps are content-addressed trees, `old_root → new_root` delta = the set of new nodes reachable from the new root and not the old; plus changed payloads. Packs bundle such sets; they carry no authority.

## 8. Incorporating other repositories

The owner keeps a list of **subscriptions**: source identity, location hints, and selections (`all`, a set of index prefixes, etc.). Selections are application policy, not protocol modes, and are **versioned inputs** to derivation, so changing a selection invalidates only affected outputs.

Imported objects keep their original owner-scoped IDs and evidence (source envelope snapshot, checkpoint, proof nodes). Incorporation is **explicit and non-transitive**: importing Bob's reply to Carol doesn't fetch Carol. Foreign references can remain unresolved; lazy bounded fetch is a rendering choice.

## 9. One incremental build engine

Inputs: verified own ops, verified imported entries, payloads, subscription selections, app config, rule versions. The engine (§II.10) has two rule shapes that share one dependency/invalidation/early-cutoff mechanism:

- **Index rules** (per entity → set of index entries). The engine diffs emissions to produce additions and **retractions**, and applies them to authenticated maps.
- **View rules** (per output key → value, reading through a tracked context). Records exact-entity deps, **range deps** (including empty ranges), config deps, and deps on other derived values.

Default rules are **pure and deterministic**. Equal accepted inputs + rule versions ⇒ equal outputs regardless of arrival order.

**Strict no-op:** recompute only dirty keys; stop propagation when a recomputed value's hash is unchanged (early cutoff); never rewrite or re-upload byte-identical files.

The same engine derives: archive and index roots, delta/commit packs, `mine`/`full` checkpoint bodies (the signing step is separate and explicit), static HTML pages, feeds.

**Pagination:** pages must not shift on historical inserts. Use content-defined boundaries over `(at, entity)` keys — the same mechanism as the authenticated tree's leaf boundaries (§II.7) with a page-sized parameter. Measure before freezing (M5).

## 10. Static hosting lifecycle

Concrete layout in §II.11. Each device writes **its own** writer paths plus content-addressed objects, nodes and checkpoints, so those never clobber each other. Every device is also a builder (C.D): when you hit "post", the phone derives the pages its change affects and pushes them. The contended paths are view heads, rendered pages and the catalog; an authority signer writes identity. One **round** (pull-bump-push) is:

1. Upload own payloads/blobs, then own commits, then advance own `w/<writer>/head.cbor`.
2. Read the live view head and every writer's head; adopt the head (merge its state) and fetch newer commits.
3. Derive: fold, update trees, sign `seq = head.seq + 1`, `prev = head`, render affected pages.
4. Upload new immutable nodes/checkpoint/records, then pages.
5. Write `views/<v>/head.cbor` **last**: compare-and-swap against the head read in step 2 where the host supports it (S3 `If-Match`, a git push), a plain write otherwise.
6. **Confirm:** re-read the view head and all writer heads. If the head isn't ours, or any writer head is ahead of our frontier, run another round (with backoff).
7. Only after a confirmed round: erase unreachable payloads/blobs, delete collected nodes, vanished pages and obsolete packs.
8. Clients tolerate inconsistent reads across pointer changes (retry, verify, commit locally atomically).

Confirmation makes parallel pushes converge (C.D): whoever wrote the head last confirms afterwards. Every commit published before that check is either covered or triggers another round, and every commit published after it belongs to a device that will run its own round.

A builder may only claim coverage of a commit once every payload/blob that commit's ops reference is available to it (otherwise its indexes would be silently incomplete).

Stage 1 notifications (SSE/WebSub/webhook) only *hint* at new heads. Stage 2 relays/mirrors accelerate transfer while preserving origin proofs. Neither is needed for correctness.

## 11. Worked examples

**A. Bob replies; Alice pulls selectively.** Bob's phone creates record `R = {type: post, text, links: [["reply", Alice/Post42], ["reply-root", Carol/Thread1]]}`, commit 81 carries `create(R)`. Bob's builder updates `archive`, `links`, `time`, and signs `mine` checkpoint seq 82. Alice's subscription to Bob selects `links` prefix `("reply", Alice)`. She verifies Bob's envelope and checkpoint, diff-walks only changed `links` nodes in her range, gets entity `Bob/X`, fetches its archive entry (proof = path nodes) and payload, imports, and rebuilds only the thread page for `Post42`. She fetches none of Bob's first 80 commits and nothing of Carol's.

**B. Bob deletes.** Bob commits `delete(Bob/X)`; new checkpoint: `archive[Bob/X]` = `del`, `links` entry retracted. Alice's next sync sees the entry vanish from her range, checks `archive[Bob/X]` → authenticated tombstone, retracts it locally and purges bytes. Bob's builder erases the payload from `o/`. A 404 alone would only have produced *Unavailable*.

**C. Lagging builder.** Bob's phone at commit 53, laptop at 91; latest checkpoint covers phone 52 / laptop 91. Valid, stale. A client seeing phone head 53 may fetch the extra commit (history path), wait, or report its view as covered through 52.

**D. Alice mirrors Bob.** Alice's `full` view includes Bob's entries with `src` = Bob's checkpoint digest; she serves Bob's evidence under `coulomb/src/<bob>/`. Her signature shows what Alice mirrors; Bob's authorship is verified against Bob's evidence.

## 12. Security and consistency invariants

1. **Stable ID:** owner + algorithm + domain-separated content digest; kind-separated (`op`/`record`/`blob`).
2. **No URL-as-authorship:** paths and hosts never prove publication; only verified signatures/proofs do.
3. **Identity:** envelope verifies to genesis in fixed depth; freshness is separate.
4. **Writer authenticity:** accepted commits follow authorized per-writer ancestry; forks detected not merged; revocation by exact terminal.
5. **Current state:** only a verified checkpoint root/proof establishes live/edited/deleted. Missing bytes are *Unavailable*.
6. **Selective claims:** a checkpoint attests scope, frontier, rule, and roots. Range completeness is structural; index correctness is delegated to the publisher.
7. **Imported provenance:** imported entries keep their actual origin; a `full` signature is not an origin signature.
8. **Reference locality:** no automatic transitive fetching.
9. **Convergence:** equal accepted inputs + pure rule versions ⇒ equal roots and outputs.
10. **Deletion:** terminal; changes root; ID survives; payload need not stay hosted; mirrors are out of scope.
11. **Local atomicity:** local verified state advances only when all required objects/proofs are consistent.
12. **Strict no-op:** unchanged logical outputs keep byte-identical artifacts and are not rewritten or re-uploaded.
13. **Rollback limits:** returning clients detect regressions; first-contact recency is not promised.
14. **No confidentiality claims.**
15. **Bounded parsing:** every decoder enforces size/depth limits (§II.2) before allocation.

---

# Part II — v1 prototype specification

All structures below are restricted CBOR (§II.2). Field names are short to keep envelopes and nodes small; the reference implementation exposes readable names. "Digest", "PublicKey", "Signature", "ObjectId" are byte strings with the layouts below.

## II.1 Algorithm registry

Every hash/key/signature value is **self-describing**: first byte = algorithm code.

| Code | Kind | Algorithm | Value length (after code byte) |
|---|---|---|---|
| `0x01` | hash | SHA-256 (mandatory) | 32 |
| `0x02` | hash | *reserved* (BLAKE3-256) | 32 |
| `0x01` | key / sig | Ed25519 (mandatory) | 32 / 64 |

So a v1 `Digest` is 33 bytes, `PublicKey` 33 bytes, `Signature` 65 bytes. Verifiers reject unknown codes and wrong lengths. SHA-256 and Ed25519 are chosen because they are native to WebCrypto (browser verification without WASM) and to every language stdlib/libsodium.

An identity's hash algorithm (genesis `h`) is used for its `IdentityId`, its objects, and its commits/checkpoints. Shared derived artifacts (tree nodes, packs) use the algorithm declared by the checkpoint's `schema`.

## II.2 Restricted deterministic CBOR

Encoding follows RFC 8949 §4.2.1 *core deterministic encoding*, restricted to:

- unsigned/negative integers in the **int64** range;
- byte strings; text strings (must be valid UTF-8; no normalization is applied or required);
- arrays; maps whose keys are **text strings only**;
- `false`, `true`, `null`.

Decoders **reject**: indefinite lengths, non-shortest integer/length encodings, map keys out of order (sorted by bytewise order of their encoded form) or duplicated, tags, floats, `undefined`, other simple values, trailing bytes, invalid UTF-8, nesting deeper than 32.

Size limits (decoders check before allocating):

| Object | Max encoded size |
|---|---|
| Identity envelope | 256 KiB |
| Commit | 1 MiB, ≤ 4096 ops |
| Record (payload) | 256 KiB |
| Blob | 64 MiB (configurable per client) |
| Tree node | 1 MiB |
| Checkpoint | 256 KiB |

Timestamps (`at`, `c`, `m`, `d`, …) are integers: **milliseconds since Unix epoch, UTC**.

The prototype implements its own encoder/decoder (~300 lines) rather than wrapping a general CBOR library, because strict *rejection* of non-canonical input is the security-relevant part. JSON may be printed for debugging only.

## II.3 Domain-separated hashing and signing

```python
def tagged_hash(alg, domain: str, data: bytes) -> Digest:
    return bytes([alg]) + HASH[alg](b"coulomb/v1\x00" + domain.encode("ascii") + b"\x00" + data)

def sign(sk, domain: str, body: dict) -> Signature:
    # body is the structure WITHOUT its "sig" field
    return bytes([0x01]) + ed25519_sign(sk, b"coulomb-sig/v1\x00" + domain.encode("ascii") + b"\x00" + cbor(body))
```

**Ed25519 verification is strict, and the same everywhere** (libsodium's `crypto_sign_verify_detached`). Two implementations that disagreed on validity would disagree about what an identity signed. A signature (R, S) on message M by public key A is valid iff:
- S < L (canonical scalar);
- A and R are canonical encodings (y < p) of curve points;
- neither A nor R has small order ([8]P ≠ identity);
- encode([S]B − [k]A) = R, with k = SHA-512(R ‖ A ‖ M) mod L (cofactorless).

The reference implementation checks this with PyNaCl, with `cryptography` plus the same prechecks in Python, or in pure Python (`coulomb/ed25519.py`, for phones and browsers). `tests/test_ed25519.py` holds all three to the same answers on adversarial inputs.

Domains are ASCII without NUL. Registered domains:

| Domain | Used for |
|---|---|
| `identity-genesis` | `IdentityId` |
| `object` | `ObjectId` digests (ops, records, blobs) |
| `controller-cert` | sig + digest of controller certificates |
| `authority` | sig + digest of authority states |
| `commit` | sig + digest of commits |
| `checkpoint` | sig + digest of checkpoints |
| `tree-node` | tree node digests |
| `tree-boundary` | tree chunk boundaries |
| `pack` | pack digests |

The **digest of a signed structure** is `tagged_hash(alg, domain, cbor(structure_including_sig))`.

## II.4 IDs and text forms

```python
IdentityId = tagged_hash(genesis.h, "identity-genesis", cbor(genesis))          # 33 bytes

def object_id(owner: IdentityId, kind: str, payload: bytes) -> ObjectId:
    # kind ∈ {"op", "record", "blob"}; for op/record, payload = cbor(value)
    d = tagged_hash(alg_of(owner), "object", cbor([owner, kind, payload]))
    return owner + d                                                          # 66 bytes in v1
```

`cbor([owner, kind, payload])` has a fixed prefix before the payload bytes, so large blobs hash in streaming fashion. Including `owner` means identical content under two owners has unrelated digests; including `kind` stops a blob being reinterpreted as a record or op.

`WriterId` = 16 random bytes chosen by the controller when granting.

**Text forms** use lowercase RFC 4648 base32 without padding (`b32`):
- identity: `c1i` + b32(IdentityId) — e.g. in URLs, follow commands.
- object: `c1o` + b32(owner) + `.` + b32(digest).
- writer: b32(WriterId) (26 chars).
- Within a repository's own paths, only b32(digest) is used.

## II.5 Identity structures

```python
IdentityGenesis = {
    "t": "coulomb.genesis", "v": 1,
    "h": 1,                                  # hash alg code for this identity, fixed forever
    "nonce": bytes16,
    "recovery": {"keys": [PublicKey, ...], "k": int},   # 1 <= k <= len(keys)
    "controller": PublicKey,                 # generation-0 controller
    "locations": [text_url, ...],            # base URLs, each ending in "/"
    "at": int,
}

ControllerCert = {                           # only for generation >= 1
    "t": "coulomb.controller", "id": IdentityId, "gen": int, "key": PublicKey, "at": int,
    "sigs": [[recovery_key_index, Signature], ...],   # domain "controller-cert", over body without "sigs"
}

AuthorityState = {
    "t": "coulomb.authority", "id": IdentityId, "gen": int, "rev": int,   # rev strictly increases across gens
    "locations": [text_url, ...],
    "writers":    [[WriterId, WriterGrant], ...],       # sorted by WriterId
    "publishers": [[PublicKey, {"views": [text, ...]}], ...],  # sorted by key; "*" = all views
    "prev": Digest | None,                   # previous authority digest (audit aid only)
    "at": int,
    ? "retired": Digest,                     # latest RetiredWriters link (absent = none)
    "sig": Signature,                        # controller of "gen", domain "authority"
}

WriterGrant = {
    "key": PublicKey, "label": text, "at": int,
    "end": None | [seq, Digest] | "none",    # None = active; [seq,digest] = terminal; "none" = reject all
    ? "inbox": [text_url, ...],              # where this writer uploads (default: the locations)
    ? "scope": {"types": [text, ...], "delete": bool},   # what its ops may introduce (C.S)
}

RetiredWriters = {                           # coulomb/retired/<d>.cbor, d = tagged_hash("retired", cbor)
    "t": "coulomb.retired", "id": IdentityId, "prev": Digest | None,
    "writers": [[WriterId, WriterGrant], ...],   # revoked writers whose terminal a checkpoint covered
}

AdminCert = {                                # v4; signed by the controller of "gen", domain "admin"
    "t": "coulomb.admin", "id": IdentityId, "gen": int, "key": PublicKey, "label": text, "at": int,
    "sig": Signature,
}

IdentityEnvelope = {"genesis": IdentityGenesis, "cert": ControllerCert | None, "auth": AuthorityState,
                    ? "admin": AdminCert}       # present iff an admin (not the controller) signed "auth"
```

AuthorityState (v4) gains `? "revoked": [PublicKey, ...]` (sorted, unique): admin keys revoked in this generation.

(Lists of pairs replace maps because map keys must be text.)

**verify_identity(env, expected_id, last_seen) → VerifiedAuthority | Conflict | Rollback | Invalid**

1. `tagged_hash(genesis.h, "identity-genesis", cbor(env.genesis)) == expected_id`.
2. If `auth.gen == 0`: `cert` must be null; controller = `genesis.controller`. Else `cert.id == expected_id`, `cert.gen == auth.gen`, ≥ `k` **distinct** valid recovery signatures; controller = `cert.key`.
3. `auth.id == expected_id`. Signer = controller if `admin` is absent. Otherwise `admin.id == expected_id`, `admin.gen == auth.gen`, `admin.sig` is valid under the controller, `admin.key ∉ auth.revoked`, and the signer is `admin.key`. `auth.sig` must be valid under the signer.
4. Writers/publishers sorted, unique, well-formed; locations are `https://` (or `http://localhost`, `file:` in dev mode).
5. Against `last_seen = (gen, rev, digest)`: lower `(gen, rev)` → **Rollback** (keep last_seen); equal `(gen, rev)` with different digest → **Conflict** (freeze identity); otherwise accept and remember.
6. Against the remembered revoked admin keys of this generation: if the signer is one of them, or `auth.revoked` omits one → **Rollback**. A new generation starts a fresh set.

## II.6 Commits and ops

```python
Op = {"op": "create", "v": ObjectId, "at": int}           # entity ID == v
   | {"op": "edit",   "e": ObjectId, "v": ObjectId, "at": int}
   | {"op": "delete", "e": ObjectId, "at": int}

op_id(owner, op) = object_id(owner, "op", cbor(op))

Commit = {
    "t": "coulomb.commit", "id": IdentityId, "w": WriterId,
    "seq": int,                 # 1, 2, 3, ...
    "prev": Digest | None,      # None iff seq == 1
    "at": int,
    "ops": [Op, ...],
    "sig": Signature,           # writer key, domain "commit"
}
```

**accept_commit(c, verified_authority, writer_state)**:
1. writer grant exists for `c.w` in the authority; signature valid under grant key.
2. `seq == 1 and prev is None`, or `prev` == digest of the accepted commit at `seq-1`.
3. if grant `end == "none"` → reject; if `end == [s, d]` → accept only `seq < s` on the chain ending in `d`, or `seq == s` with digest `d`.
4. every `v`/`e` ObjectId has `owner == c.id`.
5. a second validly-signed commit at an already-accepted `seq` with a different digest ⇒ store **ForkEvidence**, freeze writer at the last common seq.

Ops with identical encodings across commits are the same op (idempotent).

## II.7 Authenticated ordered maps ("trees")

Archive and all indexes are **content-defined B-trees** (prolly-tree family): history-independent (the same key/value set always yields the same root, independent of insertion order — required for invariant 9), O(log n) node changes per update, static-hostable as immutable content-addressed nodes, and range/non-membership proofs are simply *the nodes visited*.

**Keys** are byte strings ordered bytewise. Composite keys use the ordered tuple encoding (§II.8). **Values** are arbitrary CBOR.

**Nodes:**

```python
Leaf  = {"t": "tree", "l": 0, "e": [[key, value], ...]}                  # keys strictly increasing
Inner = {"t": "tree", "l": L, "e": [[first_key, child_digest, count], ...]}   # L >= 1
node_digest = tagged_hash(alg, "tree-node", cbor(node))
```

`first_key` is the smallest key in the child subtree; `count` is the number of leaf entries under it (enables counts and offset paging).

**Chunking:** parameter `Q` (target fanout; v1 = **32**, fixed by schema `coulomb.tree@1`). Entry `e` at level `L` closes its node iff

```python
boundary(L, k) = int.from_bytes(tagged_hash(alg, "tree-boundary", cbor([L, k]))[1:9], "big") < 2**64 // Q
```

where `k` is the entry's key (leaf) or `first_key` (inner). The last entry of a level always closes its node. Build level 0 from all entries, then level L+1 from the nodes of level L, until a level has exactly one node: that node is the root. To guarantee termination, at `L == 24` all remaining entries go into a single node. The empty map's root is the digest of `{"t":"tree","l":0,"e":[]}`.

Boundaries depend only on keys, so changing a value rewrites exactly one leaf-to-root path; inserting/removing a key affects only its neighborhood at each level.

**Verification (range query `[lo, hi)` against a signed root):**

```python
def verify_range(root, lo, hi, fetch) -> list[(key, value)]:
    walk(root, level=None, lower=MIN, upper=MAX)
    # walk(d, lower, upper):
    #   node = fetch(d); check tagged digest == d; size limits;
    #   check level == parent level - 1 (or leaf at 0);
    #   check keys strictly increasing, all within [lower, upper);
    #   inner: check entry i's first_key == first key actually found in child i
    #          (verified recursively); child i bounds = [first_key_i, first_key_{i+1} or upper);
    #          recurse only into children whose bounds intersect [lo, hi)
    #   leaf: emit entries in [lo, hi)
```

Because sibling bounds are contiguous and every visited node is digest-checked, the result is **complete** for `[lo, hi)` relative to the signed root. Membership and non-membership of a single key are the special case `[k, k+)`. The returned proof material is just the list of visited node bytes, which can be shipped in a pack.

A verifier does not need to check that boundaries were chosen correctly to get completeness; it MAY check them (recomputing `boundary`) to reject non-canonical trees, and auditors MUST.

**Diff:** walking two roots and skipping equal child digests yields added/removed/changed keys in time proportional to the change, not the map size. Delta packs and incremental sync are built on this.

## II.8 Ordered tuple key encoding ("ckey")

Concatenation of typed elements, order-preserving under bytewise comparison:

| Tag | Element | Encoding |
|---|---|---|
| `0x10` | uint64 | tag + 8 bytes big-endian |
| `0x20` | bytes | tag + data with `0x00` → `0x00 0xFF`, then terminator `0x00` |
| `0x30` | text | tag + UTF-8 with the same escaping and terminator |

A prefix of elements is a key-range prefix: `ckey(a)` ≤ any `ckey(a, …)` < `ckey(a) + b"\xff"`.

ObjectIds in keys are encoded as **two** bytes elements, `owner` then `digest`, so "everything about owner X" is a prefix. IdentityIds are one bytes element.

## II.9 Records, links, and the core indexes

**Record** (an entity's payload) is a CBOR map with these core-reserved fields; everything else is app-defined:

```python
Record = {
    "type": "coulomb.microblog.post@1",           # required; "<namespace>.<name>@<major>"
    "nonce": bytes16,                              # SHOULD; distinguishes identical content (anti-confirmation, reposts)
    "links": [[rel, target], ...],                 # optional; sorted, unique
    "embeds": [{"id": ObjectId, "mime": text, "size": int, "name"?: text}, ...],  # optional, owner's blobs
    ...app fields...
}
target = ObjectId (bytes, 66) | IdentityId (bytes, 33) | URL (text)
```

`links` is the generic relation mechanism that lets one index serve many apps. Registered rels for v1:

| rel | target | meaning |
|---|---|---|
| `reply` | ObjectId | direct parent |
| `root` | ObjectId | thread root |
| `quote` | ObjectId | quoted entity |
| `mention` | IdentityId | mentions an identity |
| `about` | URL | discussion/bookmark/annotation of a URL (normalize: lowercase scheme+host, drop fragment) |
| `tag` | text | hashtag (lowercased; target is text) |

**Core indexes** (rule `coulomb.mine@3` always emits these; apps may add more):

| Map | Key | Value | Emitted for |
|---|---|---|---|
| `archive` | `ckey(owner, digest)` of entity | WireEntry | every entity with a create or delete |
| `time` | `ckey(type, c, owner, digest)` | WireEntry (no `src`) | live entities (`c` = created_at) |
| `links` | `ckey(rel, target…, c, owner, digest)` | WireEntry (no `src`) | each link of each live entity |

Target encoding in `links` keys: ObjectId → two bytes elements; IdentityId → one bytes element; URL/tag → one text element. Hence:
- replies to anything of Alice: prefix `ckey("reply", Alice)`
- replies to one post: prefix `ckey("reply", Alice, post_digest)`
- discussion of a URL: prefix `ckey("about", url)`
- Alice's posts newest-last: prefix `ckey("coulomb.microblog.post@1")` on `time`.

**Entry-carrying indexes.** `time` and `links` values are the entity's own WireEntry, which holds ids and timestamps but no plaintext, so erasure still never requires scrubbing index nodes. A selective reader therefore gets the verified current state from the matched index entry itself:
- it fetches no archive path for additions;
- it does no re-check of held entities when the archive root changes, because any edit changes the carried value;
- it consults the archive only for keys that vanished, to tell deletion (a tombstone) from leaving the selection.

App rules can opt in with `index.entry_value(e)`. Values that disagree for the same entity, or don't parse, fall back to the archive.

**Provenance.** A full view's evidence for an import is whichever path the importer walked: archive or index. A third party checks it with `sync.verify_import`. The candidate keys (`index.core_keys`) are all computable from the claimed entry and record, so no locator is stored.

Apps that put plaintext into index values (e.g. search tokens) must handle erasure by repacking.

**Initial app record types:**

```python
{"type": "coulomb.microblog.post@1", "text": markdown_text, "lang"?: text, ...core fields}
{"type": "coulomb.profile@1", "name": text, "bio"?: text, "avatar"?: ObjectId(blob)}   # latest by `time` wins
{"type": "coulomb.bookmark@1", "title"?: text, "note"?: text, "links": [["about", url]]}
```

## II.10 Checkpoints

```python
Checkpoint = {
    "t": "coulomb.checkpoint", "id": IdentityId,
    "view": "mine",
    "seq": int,                          # strictly increasing per (id, view)
    "prev": Digest | None,               # previous checkpoint of this view
    "rule": "coulomb.mine@3",
    "schema": "coulomb.tree@1",
    "auth": [gen, rev, Digest],          # authority state the signer was validated against
    "frontier": [[WriterId, seq, Digest], ...],     # sorted; seq 0 / digest None = covered nothing yet
    "sources": [[IdentityId, view, seq, Digest], ...],   # [] for "mine"
    "roots": {"archive": Digest, "time": Digest, "links": Digest, ...},
    "at": int,
    "signer": PublicKey,
    "sig": Signature,                    # domain "checkpoint"
}
```

**verify_checkpoint(cp, verified_authority, last_seen)**: `cp.id` matches; `signer` is a publisher in the **current** verified authority with `view` in scope; signature valid; `cp.auth` `(gen, rev)` ≤ current; `seq` ≥ last seen for this view; `rule`/`schema` supported. Equal seq with a different digest is a **Sibling** (v4; was Conflict): a parallel push by another publisher. The client keeps what it has and waits for a higher seq. A builder extending the chain signs `seq = max(head.seq, own latest seq) + 1`, `prev = digest(head)`, and a frontier ≥ the head's frontier for every writer. It never pushes a frontier lower than the live head's.

## II.11 Static layout

Paths are relative to each location base URL (which ends in `/`). `<d>` = b32 of a digest; `<sh>` = its first 2 chars (directory sharding for hosts that dislike huge directories).

| Path | Content | Mutability / caching |
|---|---|---|
| `coulomb/identity.cbor` | IdentityEnvelope | mutable · `no-cache` |
| `coulomb/views/<view>/head.cbor` | latest Checkpoint | mutable · `no-cache` |
| `coulomb/views/<view>/cp/<d>.cbor` | historical checkpoints by digest (v4; parallel pushes never collide) | immutable |
| `coulomb/w/<writer>/head.cbor` | copy of that writer's latest Commit | mutable · `no-cache` |
| `coulomb/w/<writer>/c/<seq>.cbor` | Commit | immutable |
| `coulomb/n/<sh>/<d>` | tree node | immutable |
| `coulomb/o/<sh>/<d>` | record/blob bytes (owner = this identity) | content-immutable, **removable** · short max-age |
| `coulomb/p/<d>.cbor` | pack | immutable |
| `coulomb/p/catalog.cbor` | pack catalog (derived, unsigned hint) | mutable |
| `coulomb/retired/<d>.cbor` | RetiredWriters link (named by the authority) | immutable |
| `coulomb/src/<b32 IdentityId>/…` | imported evidence: envelope snapshot, checkpoints, nodes, objects (same sub-layout) | as above |
| anything else | derived HTML/feeds/assets | per app |

Clients add a cache-busting query on mutable paths when hosts ignore cache headers. Object URLs never serve tombstones: deletion status comes **only** from the archive. A removed object returns 404 ⇒ *Unavailable* unless the archive says deleted.

**Pack:** `{"t": "coulomb.pack", "items": [[kind, bytes], ...]}` with kind ∈ `node | commit | object | checkpoint | envelope`. Each item self-verifies by recomputing its digest; a pack adds no authority. **Catalog:** `{"t": "coulomb.catalog", "packs": [{"d": Digest, "writer"?: [WriterId, from_seq, to_seq], "roots"?: [Digest...]}]}` — lets history catch-up and cold start fetch a few packs instead of many small files.

## II.12 Derivation engine (prototype design)

Local state lives in one SQLite database plus a content store directory (both available in CPython and Pyodide).

**Fact tables (inputs):** `identities`, `writers`, `commits`, `ops`, `objects` (presence + bytes path), `imports` (entries from sources with provenance), `subscriptions`, `config`.

**Pipeline per build:**

```text
1. ingest      verified commits/imports   -> changed entity set E
2. fold        recompute ArchiveEntry for E (pure fold, §4)   -> changed entities E'
3. index       for each index rule r, for e in E': emissions_r(e) ; diff vs stored -> ΔK_r (adds/removes)
4. trees       apply ΔK to each map -> new roots (only touched paths rebuilt, nodes stored)
5. invalidate  view derivations whose deps hit E' (entity deps), ΔK (range deps), changed config/rule versions
6. recompute   demand-driven from top-level "site" rule; memoized; early cutoff on unchanged value hash
7. emit        output manifest {path: digest}; write/upload only paths whose digest changed; delete vanished paths
8. checkpoint  (separate, explicit) publisher signs roots + frontier
```

**Rule interfaces (Python):**

```python
@index_rule("coulomb.links@1", map="links")
def links(entity: EntityState, record: dict) -> Iterable[tuple[bytes, Any]]: ...

@view_rule("microblog.thread@1")
def thread(ctx: Ctx, key: ObjectId) -> Output: ...

class Ctx:                                   # every read records a dependency
    def entity(self, eid) -> EntityState | None             # ("entity", eid)
    def record(self, value_id) -> dict | None               # ("object", value_id)
    def range(self, map, lo, hi, limit=None) -> list[(k,v)] # ("range", map, lo, hi) — also when empty
    def config(self, name) -> Any                           # ("config", name)
    def derive(self, rule_id, key) -> Any                   # ("derived", rule_id, key)
```

Dependency storage: `deps(rule, key, kind, a, b)`; range deps are matched by `map = ? AND lo <= changed_key AND changed_key < hi`. Limited ranges (`limit=N`) are conservatively invalidated by any change in `[lo, hi)`. A rule's ID includes its version; bumping it invalidates all its memos.

**Determinism rules for rule authors:** no clock, randomness, network, or filesystem access; only `Ctx` reads; output must be a function of inputs. The engine can verify this in tests by rebuilding from scratch in shuffled ingestion order and comparing roots and manifests.

**Publication targets** implement `put(path, bytes)`, `delete(path)`, `get(path)` (optional), and a batch commit; v1 targets: local directory and git working tree. Later: S3-compatible, GitHub API, Cloudflare Pages.

## II.13 Sync client

```python
class Fetcher(Protocol):
    def get(self, url: str) -> bytes | NotFound | Error     # implementations: HTTP, directory, in-memory (tests)

sync_source(sub, store) -> SyncReport:
    env  = fetch_first_ok(loc + "coulomb/identity.cbor" for loc in known_locations ++ sub.locations)
    auth = verify_identity(env, sub.id, store.last_seen(sub.id))
    if loc not in auth.locations: auth = refetch from auth.locations   # the identity moved (see below)
    cp   = first checkpoint that verifies and isn't older than store.last_cp(sub.id),
           trying auth.locations ++ [loc] ++ sub.locations
    if cp.digest == store.last_cp_digest: return Unchanged
    for sel in sub.selections:                          # e.g. ("links", prefix ckey("reply", me))
        changes = diff_range(store.old_root(sel.map), cp.roots[sel.map], sel.range)  # fetch only new nodes
    affected = entities(changes) ∪ previously_held_entities_whose_index_entries_vanished
    entries  = verify_range on cp.roots["archive"] for each affected entity
    payloads = fetch + check digest for live entries (and embeds per policy)
    store.commit_atomically(env, cp, proof_nodes, entries, payloads)   # then derive
```

**Evolving locations.** An identity has any number of canonical locations, in order of preference, and any admin device can change them with a new authority revision. Readers try the locations of the newest authority they've verified before their own hints (e.g. the address they followed). A location that lags (a mirror catching up) or serves no checkpoint is skipped in favor of the next one. To move, the owner adds the new address, makes it primary, then retires the old one while still publishing there. The old copy then carries an authority that lists only the new addresses. A reader who arrives through the old link verifies that authority, sees it was found at an address no longer listed, and re-fetches the identity from the listed ones. Once readers have seen the move, the old address can go stale or disappear.

`selections` forms in v1: `{"map": "links", "prefix": ckey(...)}`, `{"map": "time", "prefix": ...}`, `"all"` (whole archive). History-mode subscriptions additionally fetch commits/packs per writer.

## II.14 Keys and devices (prototype)

- `coulomb init` generates genesis with `n` recovery keys and threshold `k` (default 1-of-1 for dev; recommend 2-of-3), a controller key, and a first writer + publisher grant on the same device. Recovery secrets are exported to files the user is told to move offline.
- Adding a device: the new device generates a writer key and a device key, and prints a request (b32 CBOR). Any admin device runs `coulomb device-grant <request>`, which grants the writer plus a `mine` publisher for the device key and publishes a new authority revision. To make the new device an admin too, the controller signs an `AdminCert` for its device key (`coulomb admin-cert <request>`), and the device installs it (`coulomb admin-install`). `init` makes the first device an admin as well as the controller.
- Secret keys are stored under `.coulomb/keys/` with 0600 permissions, **unencrypted in the prototype** (to be replaced by OS keystore / passphrase encryption).

---

# Part III — Implementation plan (Python)

## III.1 Stack

- Python ≥ 3.12; packaged with `pyproject.toml`; runs under CPython and Pyodide (same rule as the old project: Python is the canonical implementation; other-language implementations come later and must pass the shared test vectors).
- Dependencies: **PyNaCl** (Ed25519; available in Pyodide), stdlib `hashlib`, `sqlite3`. Own CBOR codec. App layer later: `markdown`, `jinja2`.
- Tests: `pytest`, `hypothesis` (codec round-trips and rejection, tree history-independence).
- No network code in core modules; HTTP lives behind `Fetcher`/publish targets so hostile byte streams are testable offline.

## III.2 Package layout

```text
coulomb/
  codec.py        restricted CBOR encode/decode, limits
  crypto.py       alg registry, tagged_hash, sign/verify
  ids.py          IdentityId/ObjectId/WriterId, b32 text forms, ckey tuple encoding
  identity.py     genesis, controller certs, authority states, verify_identity
  writer.py       commits, accept_commit, fork evidence
  fold.py         op -> ArchiveEntry current-state fold
  tree.py         content-defined B-tree: build, update, verify_range, diff
  checkpoint.py   checkpoint body/sign/verify
  store.py        SQLite schema + content store, atomic commits
  derive.py       engine: index rules, view rules, deps, early cutoff, manifests
  index.py        coulomb.mine@3 core rules: archive, time, links; wire entries
  sync.py         Fetcher, sync_source, history catch-up
  publish.py      layout, directory/git targets, staged ordering, erasure
  pack.py         packs and catalogs
  cli.py          `coulomb` command
apps/microblog/   records, HTML view rules, templates
tests/            unit tests + vectors/ (shared cross-language test vectors)
```

## III.3 Milestones (each ends with passing tests; the vectors directory grows each milestone)

**M0 — Wire kernel.** `codec`, `crypto`, `ids` (incl. ckey). Tests: canonical round-trip; rejects duplicate/unsorted keys, non-shortest ints, indefinite lengths, tags, floats, trailing bytes, bad UTF-8, depth/size limits; domain separation (same bytes, different domain ⇒ different digest/sig fails); unknown alg; ckey ordering property test against tuple ordering. Emit `tests/vectors/m0/*.cbor` + expected digests.

**M1 — Identity + writers.** Genesis/cert/authority, `verify_identity`, commits, `accept_commit`, fork evidence. Scenarios: two identities × two devices; controller recovery to gen 1 with 2-of-3; rollback and same-revision conflict detection; terminal revocation accepting exactly up to the terminal; fork detection; ops targeting foreign owners rejected.

**M2 — Fold, tree, archive, deletion.** `fold`, `tree`, `checkpoint`, `store`, minimal `publish` to a directory. Tests: tree history-independence under shuffled inserts (hypothesis); verify_range completeness and rejection of tampered/omitted/misordered nodes; non-membership; edit precedence; delete terminal (late future-dated edit can't resurrect); orphan edits; archive root changes on delete while ID stable; bare 404 ⇒ Unavailable; erasure removes object files and commits still verify.

**M3 — Selective proof-carrying sync.** `links`/`time` indexes, `sync` with directory and in-memory fetchers. Acceptance: Alice follows Bob with selection `ckey("reply", Alice)`; Bob replies (with unresolved Carol `root` link); Alice imports it fetching **no commits** and nothing of Carol (assert on fetcher request log); Bob deletes ⇒ Alice retracts via authenticated tombstone; stale checkpoint and lagging-frontier cases reported correctly; tampered range proof rejected.

**M4 — Unified build + microblog.** `derive` engine with view rules; microblog HTML (post, thread, author feed, tag) and `full` view with imported provenance. Tests: new reply invalidates a previously-empty thread range; delete retracts; subscription change rebuilds only affected outputs; unrelated source frontier change ⇒ **zero** file writes (assert manifest and mtimes); shuffled-order rebuild yields identical manifest.

**M5 — Performance and transport.** Packs/catalogs, commit-range packs, content-defined pagination, HTTP fetcher with cache-busting, git/S3 targets, optional notification hints. Measure requests, bytes, rebuild locality, node-size distribution, erasure/repack cost; then tune `Q` and page parameters.

**End-to-end acceptance (unchanged in substance):** Alice follows Bob for replies only; Bob replies with an unresolved Carol parent; Alice verifies against Bob's current identity and checkpoint without fetching Carol or Bob's history; Bob deletes; a proof-backed tombstone updates the same ID and the archive root; Alice retracts; only affected pages and artifacts change; a cold-start client imports a verified current-state selection without historical payloads.

## III.4 Advice to the implementing agent

Start with the smallest verifiable `mine` checkpoint, the three core maps, one foreign import, and one signed deletion. Don't add mandatory global histories, full replication of followed accounts, consensus, SQL/DSLs for rules, or a repository network. Optimizations must not change the meaning of signatures, owner references, tombstones, or coverage. Every wire-format decision gets a test vector.

---

# Appendix A — Changes from v0.8

1. **Entity ID = ObjectId of its original record** (as in v0.8, now made exact). `create(v, at)` introduces record `v` as an entity with ID `v`. The op adds only the signed timestamp. Edits and deletes reference that ID, and the archive maps it to the current value or a tombstone. Ops are still individually addressable (`op_id`) for tie-breaking and evidence.
2. **Ops are inline in commits** (instead of `added: [ObjectId]` pointing at separately fetched op objects). Ops carry no plaintext, so this doesn't conflict with erasure, and it removes one fetch per op. Ops are still individually addressable by `op_id`.
3. **ObjectId "role" became `kind` ∈ {op, record, blob}**, and the exact framing is now specified (§II.4).
4. **Object URLs never serve tombstones.** Deletion status comes only from the archive map. v0.8's "live payload OR tombstone" path is gone.
5. **One checkpoint signs a map of roots** (archive + indexes) rather than one `output_root`, so indexes and archive are consistent under one signature.
6. **Authenticated map chosen:** content-defined B-tree (prolly-tree family) with Q = 32; range proofs = visited nodes; diff = digest-skipping walk.
7. **Generic `links` and `time` indexes** replace an app-specific `reply_to` index; replies, mentions, URL discussions, and tags all use `links`.
8. **Text-key-only CBOR maps** mean writer/publisher/frontier collections are sorted arrays of pairs.
9. **Payload nonce** recommended to resist confirmation of erased low-entropy content.
10. **Builder coverage rule:** a commit can't be covered until all payloads its ops reference are available to the builder.
11. **Python is the reference implementation**, with shared test vectors for future implementations in other languages.

# Appendix B — Decisions still open (defaults chosen; revisit with data)

| Topic | v1 default | Revisit when |
|---|---|---|
| Tree fanout `Q` / max node size | **32** / 1 MiB (kept after M5 measurement, Appendix C) | archive-entry slimming (C.M5) lands |
| Page chunking parameter | target 20, max 3×target, min-size merging opt-in (M5 measurement) | app UX feedback |
| Secret key storage | plaintext 0600 files | before any non-developer use |
| Recovery-key rotation | not supported (new identity) | after M4 |
| Multiple competing publishers per view | **decided (v4, C.D):** every device publishes `mine` by pull-bump-push; siblings are tolerated; confirmation guarantees convergence. `full` stays with the publishers its scope names | — |
| Notification/inbox for unknown repliers | out of scope (follow-based only) | Stage 1 design |
| Encrypted/private messages | out of scope | separate design |
| Profile as singleton | latest `coulomb.profile@1` by `time` | if apps need other singletons |
| URL normalization for `about` | minimal (scheme/host case, drop fragment) | URL-discussion app work |
| Authority revocation of *publishers* invalidating old checkpoints | current authority must still grant signer | if archival verification is needed |

# Appendix C — Implementation notes (prototype, November 2026)

M0–M5 are implemented in `coulomb/` and tested in `tests/test_m{0..5}_*.py`; `bench/m5.py` reproduces the measurements below. `examples/mini_site.py` and the `microblog/` app are downstream apps built only from the public primitives. Decisions and simplifications made while implementing:

**Store.** Content is plain files; SQLite is only an index (see C.F below). A device directory holds `files/` (laid out exactly like a published location: a partial clone), `cache/` (device-private derived data) and `index.sqlite`. An erased object keeps its index row with `held = 0` and loses its file, so "seen and erased" is distinct from "never seen". Builder coverage relies on this distinction.

**Who publishes what** on a shared location (v4, C.D):
- An authority signer (the controller or an admin) writes `identity.cbor`.
- Every device writes:
  - its own writer paths;
  - the objects its own ops introduced that are still reachable;
  - the commits and objects of inbox writers it pulled (republishing them to the location);
  - nodes, checkpoints, view heads and rendered pages.
- Devices holding the whole current state (history or a complete anchor) also maintain packs and the catalog.
- Devices with subscriptions and a `full` publisher scope publish `full` and source evidence.
- Every device deletes the own objects it knows to be erased (after a confirmed round), including payloads another device introduced.

Commits, checkpoints and objects are never deleted just because they left the current file set; only explicit erasure removes objects. Tree nodes and packs are derived: nodes reachable from the last `NODE_RETAIN = 3` checkpoints of each view stay hosted (so readers mid-sync across a head change still find them). Own nodes are reference-counted (parents + pins from cached and retained roots); `build()` collects the ones that reach zero, in O(garbage), and the deletions reach hosts through the publish journal. Derived app files (HTML) are deleted when they vanish. `Repo.publishable(path)` decides which device may publish which path: immutable content from anyone, a mutable head only from its producer.

**Coverage cap.** `Store.advance` folds toward each writer's accepted limit. When an entity's resulting current value is not held locally, it lowers that writer's coverage below the op that set it, and repeats. A checkpoint therefore never covers a commit whose content the builder couldn't index (Appendix A.10). History catch-up retries missing payloads of uncovered ops on every pull.

**Sync range reads.** `sync_source` applies `tree.diff(old_root, new_root)` to each selected range: both trees are expanded level by level and node pairs present on both sides are skipped (with content-defined chunking a shared node means identical entries). Network and CPU are proportional to changed nodes. The first sync of a selection, or one whose old nodes are gone, walks the range in full. Per-selection results are stored (`sub_keys`), so changing a selection or recovering from a partial import needs no old tree.

**Imported entity lifecycle:**
- A held entity that leaves the selected ranges is looked up in the source archive. A tombstone is kept (a tiny, terminal entry; bytes purged). A live entry is dropped.
- Core-index values carry the entity's entry, so any edit changes a selected key's value and shows up in the diff. Only selections over app indexes (whose values don't carry entries) re-check their entities when the source archive root changes.
- An import that is missing payload bytes reports `unavailable` and leaves the checkpoint unmarked, so the next sync retries.
- `src` records the source checkpoint at which the entry last changed (not the latest one), so re-syncing doesn't churn every imported entity's index emissions.

**Index rules** are enforced to emit keys ending in the entity's `(owner, digest)` elements. `Store.add_rule` re-emits for all entities when a rule's version changes. Every index gets a tree in both `mine` (own entities) and `full` (all held entities).

**Trees are updated path-locally** (`tree.update`): index changes are tracked per scope (`tree_dirty`). Only nodes on the paths to changed keys are loaded, plus a right neighbor when a chunk no longer closes where it used to. Each level is re-chunked from the first affected node until a chunk closes on a boundary the old chunking also had, and the removed/added child refs become the changes for the level above. Two changes in 200k entries load 14 of 6,536 nodes. Property-tested (with `diff`) against a full `build` for q = 2…32.

**Derivation engine.** See C.F. In the microblog app, a backdated post re-renders exactly one feed page and one post page. An unrelated source frontier change recomputes nothing and writes nothing.

**Writer terminals.** If a revocation terminal names a commit the store doesn't hold, only the part of the chain before any known fork is accepted (or nothing, if no fork is known). This is conservative. Builders normally hold the terminal because they pull all writers.

## C.M5 — Performance and transport

**Packs** (`pack.py`; catalog at `coulomb/p/catalog.cbor`, an unsigned hint). Every pack item self-verifies; a bad pack is skipped and the reader falls back to individual files.
- *Commit-range packs*: aligned blocks of 64 commits per writer, so a full block's pack never changes. Used by history catch-up (`pull_writer`, `audit_source`).
- *Node packs*: a snapshot of every node reachable from the latest `mine` checkpoint plus a chain of deltas (new nodes since the previous checkpoint). A new snapshot is cut when the deltas exceed half its size. Nodes carry no plaintext (archive entries and the entries carried by core indexes are ids and timestamps), so erasure never forces these to be rebuilt.
- *Record packs*: live records in content-defined chunks over record ids (`RECORD_CHUNK = 64`, same boundary scheme as pages). A new or erased record changes only its own chunk (or splits it); all other chunks keep their digest and are never re-uploaded.
- Readers use node and record packs for whole-map (`ALL`) selections and remember which record packs they've seen; narrow selections fetch individual nodes, since a pack would carry mostly unwanted data.

**Targets**: `DirTarget`, `GitTarget` (commits, and optionally pushes, only when something changed) and `S3Target` (path-style SigV4; reproduces the AWS documentation's signature example). Per-path `Cache-Control` comes from `layout.cache_control`: `no-cache` for heads, identity and catalog; immutable for nodes, packs, commits and checkpoints; five minutes for objects, which are removable.

**Push hints** (`hints.py`) are unsigned `{id, view, seq, locations}` notes. `HintServer` queues them for the application's thread, and `handle_hint` runs an ordinary verified sync only when we follow that identity and the hint is ahead of what we've verified. A forged hint costs one cheap check.

**Lookup and audit** (`sync.py`):
- `lookup()` is a verified point lookup returning the five-way result (`live`, `deleted`, `unavailable`, `absent`, `not_covered`), for lazily resolving foreign references without importing them.
- `audit_source()` replays a source's writers through the checkpoint frontier and recomputes its roots, catching an authorized-but-dishonest publisher that a selective client can't detect (tested: a `links` root that omits one reply).

**Measurements** (`python -m bench.m5`; 20k archive-like entries; Bob with 1000 posts, 10% replying to Alice):

| Q | depth | nodes | leaf bytes p50 / p95 / max | lookup proof bytes | 1 value change, bytes rewritten | 10 random inserts, bytes |
|---|---|---|---|---|---|---|
| 16 | 3 | 1298 | 3.3k / 13k / 32k | 24k | 22k | 147k |
| **32** | 3 | 658 | 6.1k / 26k / 56k | 29k | 24k | 187k |
| 64 | 3 | 292 | 13k / 62k / 113k | 53k | 27k | 431k |
| 128 | 3 | 140 | 30k / 118k / 235k | 89k | 65k | 596k |

| operation | requests | bytes |
|---|---|---|
| selective cold: replies to me (100 matches) | 143 | 279k |
| selective incremental: +1 reply | 9 | 37k |
| selective incremental: +1 unrelated post | 5 | 30k |
| mirror cold, no packs / packs | 1044 / 31 | 394k / 616k |
| history catch-up (commits), no packs / packs | 1003 / 58 | 304k / 315k |
| erase one post (repacked bytes) | — | 29k (was 534k with a single combined snapshot) |

| page target | min | size p5 / p50 / p95 / max | pages changed per random insert (mean / max) |
|---|---|---|---|
| 10 | 1 | 1 / 7 / 29 / 30 | 1.21 / 2 |
| 20 | 1 | 2 / 14 / 60 / 60 | 1.25 / 3 |
| 20 | 5 | 5 / 16 / 60 / 60 | 1.23 / 3 |
| 40 | 1 | 2 / 24 / 120 / 120 | 1.34 / 3 |

**Decisions from the data:**
- **Q stays 32.** Q = 16 shrinks lookup proofs only ~15% but doubles node count, and range scans and pack listings scale with it. Q ≥ 64 makes writes 2–3× more expensive.
- **Pages**: target 20, with a max-size cut at 3× target. Without the cap the max was 4× target. A forced cut re-synchronizes at the very next natural boundary, so an insert only affects pages inside the one natural run that contains it. Min-size merging gives fewer tiny pages, but an insert can then ripple into neighboring pages, so it's opt-in (`paginate(..., min_size=)`). Locality is the promise that matters most for static hosting.
- **Records are packed separately from nodes.** This cut the cost of erasing one post by 18× (534 KB → 29 KB of repacked data).

**Findings from the measurements, and what v2 did with them:**
1. **Archive entries were large** (about 170 bytes, two-thirds of it two full ids), and leaf size dominated proof and update bytes. v2 stores digests only and omits defaults, so an entry is 42–60 bytes.
2. **Selective sync paid one archive lookup per matched entity.** At 10% selectivity that touched most archive leaves. v2's entry-carrying core indexes remove those lookups (see the v2 table below).
3. **Chunk sizes follow a geometric distribution** (p95 ≈ 4× median) at every level. This is inherent to key-only boundaries, which are what keep updates local. Bounding leaf size would require position-dependent boundaries and so give up history independence. Not changed.
4. **Mirror packs carry every index tree.** In v2 those trees carry entries, so a mirror downloads about 85% more bytes than per-file fetching, in exchange for about 50× fewer requests. A per-map node-pack split would fix this if it matters.

**After v2** (same benchmark; Q = 32):

| | v1 | v2 |
|---|---|---|
| leaf bytes p50 / p95 (20k archive entries) | 6.1k / 26k | 3.4k / 15k |
| archive lookup proof bytes | 29k | 21k |
| selective cold: replies to me (100 of 1000) | 143 req / 279k | 107 req / 45k |
| selective incremental: +1 reply | 9 req / 37k | 5 req / 3.9k |
| selective incremental: +1 unrelated post | 5 req / 30k | 2 req / 1.1k |
| mirror cold, no packs / packs | 1044 / 31 req, 394k / 616k | 1034 / 22 req, 271k / 503k |
| hosted size, 1000 posts | 1.67 MB | 1.53 MB |

The remaining selective cold-sync requests are almost all one object fetch per matching record. A record pack per selection would remove them, but a static host can't build selection-specific packs, so that is left to range reads or to hosts that serve packs on demand.

**Core additions driven by the microblog app** (`microblog/`, Appendix C):
- **Own writes apply locally at once.** `Repo.fold()` runs after every local commit and every `pull`, so `create` returns an id the app can read back, link and render immediately. `build()` still does the publication work: roots, erasure, checkpoints and packs.
- **Windowed selections.** `Selection(map, prefix, start)` restricts a selection to keys ≥ `start`. With `start = ckey(type, since)` on `time`, that is "their last N days". Packs are only used for unwindowed whole-map selections.

The app needed no app-specific index. Replies, quotes, mentions, tags, likes, reposts and follows are all `links` relations, and feeds are `time` ranges. That is evidence the two generic core indexes are the right primitives.

**Still not implemented:**
- HTTP range reads;
- a GitHub-API publish target (use `GitTarget` and push);
- node packs for `full` views;
- passphrase-protected key storage;
- recovery-key rotation;
- encrypted messages.

## C.F — Files as the source of truth; work proportional to change

**Layout.** Everything that matters is a file at its published path: identity, writer commits and heads, objects, own tree nodes, checkpoints and view heads, packs and catalog, rendered site files. Imported evidence lives under `coulomb/src/<id>/…` (their signed head, the nodes we verified, their records). This is exactly what we publish, so a device directory *is* a partial clone of a location. Any subset is valid, because everything is content-addressed or signed, and anything missing can be fetched from a location at the same path. Device-private data (engine values, the subscription list) lives in `cache/`.

**SQLite is an accelerator.** `index.sqlite` holds rows that point into the files (entities, emissions, commit and op rows, node refcounts, the publish journal, engine memos and deps). `Repo.rebuild_index()` recreates it from files alone, with no network:
- own state is refolded from our signed commits and records;
- node refcounts are recounted from the retained checkpoints;
- imported state is re-verified by running `sync_source` against a fetcher that serves our own evidence (`LocalEvidence`).

The test compares entities, emissions, roots and node refcounts before and after, and checks that the next build signs nothing new. Engine memos are a cache and are not recovered.

**Publish journal.** Every file write or delete appends to a journal. Each target has a cursor, so `publish` sends exactly the paths changed since that target's last publish (a new target gets a full listing once). Order: immutable content, then mutable heads with `mine` last, then deletes. Nothing hashes or enumerates the whole file set.

**Build is incremental end to end.**
- Fold limits are O(1) per writer when there is no fork or terminal.
- Erasure drains an `erase_queue` (values whose last reference went away).
- Record packs are content-defined runs over record ids (`vb` boundary flag): a changed record rebuilds the one run it is in.
- Node packs append deltas from a `new_nodes` queue. A new snapshot (one full walk) is made only when the deltas reach half its size, so it is amortized O(1).
- Commit packs resume from a per-writer cursor.
- Retention moves pins; GC is O(garbage).

**Derivation engine.**
- *Push marking.* Each engine reads the change log through its own cursor (`consumers`; the log is pruned to the slowest consumer), so several engines can share a store. Changes mark directly affected memos DIRTY. Marking propagates CHECK through reverse edges and flags the outputs and manifests built from those memos. Clean memos are never visited.
- *Pull with early cutoff.* A CHECK memo re-validates its derived inputs by hash.
- *Query-shaped range deps.* They record `owner=` (other people's keys can't touch an owner-scoped read). With `limit=` they are narrowed to the part actually returned, so "latest 5" ignores edits to post 100. `marks=j` restricts both the read and the dependency to keys whose boundary hash has ≥ j leading zero bits. Range deps are bucketed by the common prefix of their bounds, so a key change looks up only matching buckets. `ctx.count` is a range dependency answered by SQL COUNT.
- *Values* above 1 KiB are content-addressed files in `cache/memo/` (refcounted). Memos that nothing depends on (no dependents, not an output, not a manifest) are collected incrementally from a candidate queue.
- *Purity.* While a rule runs, direct store reads raise `PurityError`, and `Ctx` exposes no store. `Engine.verify()` recomputes clean memos and reports mismatches (hidden inputs or missed invalidation).
- *Partitioned outputs.* A manifest returns `{"files": {path: [rule, key]}, "subs": [[rule, key]…]}`. `sync_outputs(root)` re-evaluates only flagged manifests and files and returns `{path: bytes | None}`.
- *Versioning without breaking caches.* A rule can be registered with a `revision`: old memos stay valid until their inputs change, and `upgrade(rule)` forces them. `ctx.config(name, lazy=True)` reads a config value without depending on later changes, so a new template applies to pages as they are rebuilt for other reasons. `touch_config(name)` rolls it out everywhere. A new rule ID is a new rule; `prune()` drops memos of unregistered rules.

**Pagination by boundary keys.** Index emissions store `mark_level(key)` (leading zero bits of the page-boundary hash, so `is_boundary(k, 2**j)` iff `mark ≥ j`). A page starts at each boundary key.
- The page list is a `marks=` range, O(pages), and a non-boundary post doesn't even revisit it.
- A page's bounds come from limit-1 seeks to the neighboring boundaries, so a new boundary changes only the two pages it falls between.
- Pages have no maximum size: the geometric tail beyond 4.6× target is ≈1%.

`bench/scaling.py` measures adding one post (fold + build + render + publish) to the microblog app, median over 40 posts:

| N posts | ms | memos recomputed | files written | files published |
|---|---|---|---|---|
| 200 | 16 | 14 | 21 | 28 |
| 1,000 | 19 | 14 | 22 | 30 |
| 4,000 | 21 | 14 | 24 | 34 |

What is still O(N/64) per change: the pack catalog (one file listing every pack) and, on boundary posts only, the site's list of feed pages. Both are small and could be partitioned the same way.

**Shallow clients.** A reader (web, mobile) needs only the heads and the paths it reads: selective sync, `lookup` and the diff fetch nodes on demand into `coulomb/src/<id>/`, and nothing requires history. Writers no longer do either (rule @3, next section).

## C.S — Shallow and decentralized writers (rule @3)

**Folding on a checkpoint.** With precedence `(at, op_id)` and orphan edits never covered (§4), a checkpoint's archive entry is all a device needs about the ops below its frontier. The store keeps an *anchor* per owner (the frontier of a verified `mine` checkpoint) and `base` entries at that anchor (`NULL` = verified absent). `Store.advance` folds only ops above the anchor onto the base, and the frontier commits become chain bases (rows without bodies), so the next commit links to them. A *complete* anchor holds the whole archive. An *incomplete* one (a shallow writer) resolves base entries on demand with verified point lookups. A property test checks `fold(all) == fold(above, fold(below))` over random op sets.

**Coverage caps** (a checkpoint never claims what it can't account for): the winning value isn't held; an orphan edit (covered once its create is); a scoped writer's op whose value isn't held.

**Starting a device** — `Repo.bootstrap(fetcher, full=False, selections=(), targets=())`:
- *shallow*: anchor on the latest checkpoint and read `selections` of our own indexes exactly like a followed source's (diff on later reads). Editing an entity it hasn't seen costs one point lookup. Fresh creates (random nonce) need no lookup.
- *full*: a builder without history (e.g. CI with no cached index). It loads the current state from node and record packs, so erasure (which needs every reference) and every index are exact. It verifies each core root against the checkpoint and adopts the catalog, so its first build neither re-packs nor (with `targets`) re-publishes what the location already has. Cost: O(state), never O(history). A cached `index.sqlite` makes later runs O(change).
- either way, it then pulls every writer's commits above the frontier.
- `refresh()` moves a shallow anchor forward. Held base entries are updated from the archive diff (point lookups if the host already collected the old nodes), and the selections are re-read by diff.
- `rebuild_index()` is anchored too: on the latest own checkpoint (full devices: no history refold), or on the held partial clone (shallow devices, offline). Base entries come from held archive nodes and from carried `time`/`links` entries.

**Never forking yourself.** Before signing seq N, the device writes N to `writer.cbor` next to its key (fsync, then rename): a write-ahead record outside the index. If local state is behind it, `_commit` refuses (`WriterStateError`), and `recover_writer(fetcher)` adopts the published chain. The keys file remembers the locations, since the envelope may be gone too. A signed commit that is published nowhere can't be safely re-signed, so recovery fails and the writer must be replaced. `pull()` includes our own writer: a published chain that's ahead is adopted, and a conflicting one is an error.

**Inboxes.** A grant may name an `inbox`: locations where that writer uploads its commits, head and objects (e.g. a bucket prefix or repository only that device can write). It then needs no credentials for the identity's location. Builders pull each writer from its inbox, then the location (`writer_bases`), and republish what they pulled. `publishable` lets a non-publisher upload only its own writer paths and the objects its own ops introduced (`authored`). A fetched copy is never re-uploaded, since that could resurrect an erased payload. `trim_inbox(target)` deletes covered commits and objects from the inbox, never earlier, because until a signed checkpoint covers them the inbox is the builder's only copy. Erased payloads therefore leave the inbox too. The head file stays.

**Writer hints.** `{…, "writer": W, "seq": N}`: `Repo.handle_hint` pulls only writer W, and only if it is ahead. `notify_writer(endpoints)` sends one. Builders stop polling one head per writer.

**Retirement.** `retire_writers()` (controller) moves revoked writers whose terminal commit the latest checkpoint covers into a content-addressed `RetiredWriters` chain named by the authority. The authority, frontiers, `_limits` and `pull` then scale with *active* writers. Retired writers keep their final coverage. Auditors (`audit_source`) load the chain to replay their history.

**Clock skew.** `edit()` defaults `at` to `max(now, current m + 1)` (a hybrid logical clock), so an edit from a device whose clock runs behind still wins.

**Scoped writers.** `grant_writer(request, scope={"types": […], "delete": bool})`: a scoped writer's create/edit takes effect only if its value's `type` matches (exact or `prefix*`), and its deletes only if `delete`. Ops outside the scope are covered but have no effect, and their payloads are erased like any unreferenced value. Each decision is made once, while the value is held, and remembered (`scoped`). After that the archive carries the outcome, so erasure never changes it. Deletes are all-or-nothing per grant: deciding by the deleted entity's type would need its original record, which an edit erases.

`python -m bench.shallow` measures requests / KB fetched before a new device can write (N posts, built and packed):

| N | replay history | shallow (+20 newest) | then edit the oldest post | full (builder) |
|---|---|---|---|---|
| 500 | 563 / 233 | 29 / 15 | 3 / 6 | 19 / 231 |
| 2000 | 2051 / 935 | 28 / 30 | 4 / 16 | 53 / 926 |

**Not covered here:**
- ~~One designated publisher per view~~: superseded by multi-device builders (C.D).
- **Offline shallow edits are provisional.** Edits made offline to entities never seen are folded as "absent" until a fetcher resolves them; the builder's result is authoritative either way.
- **A shallow rebuild forgets verified absences.** It re-resolves them on the next online fold.
- **A cold `full` bootstrap starts without sources.** It must re-sync followed sources (O(selected source state)), and it doesn't collect retained nodes of checkpoints older than the one it started from (bounded: `NODE_RETAIN` checkpoints' worth).
- **Duplicate creates now count for the value.** A later duplicate create of the same bytes now wins over earlier edits. The reference client always adds a random nonce, so identical bytes are only re-sent deliberately (e.g. idempotent likes, whose value never changes).

## C.D — Multi-device builders (v4)

**Model.** Each device is its own writer *and* builder. When you hit "post", the phone commits, derives what its change affects (trees, checkpoint, the affected HTML pages) and pushes it to the static host. No device is special for everyday work:
- any admin device administers (§3);
- the controller only issues admin certs;
- the recovery keys only bump generations.

**Roles and grants.**
- `Repo.join` makes a writer key and a device key, and `device_request()` carries both.
- `grant_device(request)` (any admin) grants the writer and a publisher for `mine`.
- `issue_admin(request)` (controller) returns an `AdminCert` for the device key; `install_admin(cert)` stores it on the device.
- From then on the device signs authority updates itself, and the envelope carries its cert.
- `revoke_admin(key)` adds the key to `revoked`.

**A round** (`Repo.sync_publish(fetcher, target, render=None)`, the steps of §10):
1. Push own commits/objects and the own writer head.
2. Read the live `mine` head *H* and pull every writer above our coverage.
3. If *H* isn't our own latest checkpoint, **merge** it (below).
4. Build: fold, trees, checkpoint (`seq = max(H.seq, ours) + 1`, `prev = H`, frontier ≥ *H*'s).
5. `render(repo)`: the app writes its changed pages.
6. Put immutable files, then pages, then the head. The head write is a compare-and-swap when the target has `put_if` (`DirTarget` with a lock file, `S3Target` with `If-Match`/`If-None-Match`). A `GitTarget` push that's rejected resets to the remote and counts as a lost race.
7. Confirm by re-reading the head and all writer heads. A lost race, a foreign head, or a writer head ahead of our frontier means another round, with jittered backoff and at most `max_rounds`.
8. After a confirmed round: deferred deletions (erasure, collected nodes, vanished pages, obsolete packs), and the target cursor advances. Until then a target's journal is replayed in full on the next round; puts are idempotent.

**Why parallel pushes always converge.** Commits never conflict: each device appends only to its own chain, and checkpoints are content-addressed. The only shared mutable state is derived: view heads, pages and the catalog.
- Let *X* be the last device to write the head. *X* confirms after that write, so it sees every writer head published before its check. Each such commit is either covered or makes *X* run another round.
- A commit published after *X*'s check belongs to a device that will write the head later itself, which contradicts *X* being last.
- So once head writes stop, the live head covers every published commit.
- Pages follow the same argument. A device that wrote page *P* from state *S* keeps running rounds until the live head is its own and covers every writer head. Any change *c* to *P*'s inputs that is missing from *S* is either seen by that device's confirmation (so it re-renders *P*), or published later by a device that merges the live head (⊇ *S*) and re-renders *P* itself.
- Lost races cost one extra round and a briefly stale page, never lost data.

**Merging a head** (anchored devices: shallow phones, cold builders). With @3 the fold is a join over op sets: creates take the min, the winner is the max-precedence op, deletes take the min and dominate. So merging another builder's state needs no history:
- *D* = `tree.diff(our cached archive root, H.archive)`. For each changed entity, `base := join(old, new)`.
- Held entities whose covered ops lie between the old anchor and *H* get `base :=` their current entry.
- The anchor moves to the pointwise max of the two frontiers, with *H* as the checkpoint for point lookups. This is valid: an entity outside *D* has the same entry in both.
- The cached tree roots switch to *H*'s. Held entities in *D* are first set to their *H* state without marking trees dirty, then refolded, so only their real change reaches the trees.
- Re-applying an op already reflected in a base is harmless, because the join is idempotent.
- Devices with full history just pull: they already hold every op that *H* covers.

**Shallow builds.** Tree updates fetch missing nodes from the location, verified by digest. Fetched nodes are kept but not re-published. Packs and the catalog are skipped by devices that don't hold the whole state; the next complete device's round refreshes them, and readers already treat packs as hints.

**Rendering on a shallow device.** The site is a derivation of the merged `mine` state plus the device's imported (followed) entries, so any device may render it. Two pieces make that O(change) on a device that holds almost nothing:
- **On-demand reads.** The store's own-data reads complete themselves from the anchor's signed trees before answering (`Repo.Materializer`):
  - A `range` walks the cached own tree lazily (`tree.iter_range`, forward or reverse) and stops after `limit` matches. A seek for a page boundary costs O(depth + page), not O(list).
  - An `entity` is a verified point lookup plus its record.
  - A `count` uses the tree nodes' child counts (`tree.count_range`, O(depth × fanout)), corrected for keys changed locally since the last fold.
  - Learned rows are recorded silently: they change nothing, so no tree is marked and no engine is told.
  - The covered intervals are kept in `held_ranges`. A merged head diffs them (`tree.diff` restricted to each interval) so they stay exact, and those diffs are logged as changes, so pages that read them re-derive.
- **Routes.** A device that never evaluated the root manifest can't tell which outputs a change affects. The app supplies `engine.routes(changed keys) -> (sub-manifests, files, deletions, full)`, and `Engine.sync_routed` evaluates exactly those (seeded manifests are roots, so a parent the device never evaluated can't drop them).
  - The microblog routes cover the post page, the feed and tag pages that list the post, `index.html`, `feed.xml` and `tags.html`. They also cover every page showing the card of a changed or linked-to item: the post page, the list pages, the parent's page, descendants' pages, and pages of my reposts and quotes. Boundary keys add pages, or delete the page they started, and re-render the page before them.
  - A foreign profile or an own follow re-routes that author's cards. Only an own profile change (every page's header) returns `full`, which falls back to one whole-site render.
  - Tag sub-manifests (an O(list) boundary scan) are never seeded. Routes name tag pages directly.
  - Over-approximating only re-uploads identical bytes. Under-approximating would leave a stale page, so `test_shallow_phone_renders_exactly_the_full_site` checks that after every round of random posts, edits, deletes and likes, the host's pages equal a complete device's full render byte for byte.
- Measured: a phone posting to a 600–1500-post site holds about 50 entities, reads at most a few pages of tree entries, and writes 7 site files per post (`test_shallow_phone_post_reads_a_fraction_of_the_site`).
- **Limits.** A device renders imported data (counts, replies) from what *it* follows and has synced. Data imported only by another device appears once that device's round re-renders the page. Routes are app code: a new page type must be added to them, and the property test is the safety net.

**Not covered here:**
- First contact still can't detect a replayed old envelope (§3), and that now includes a revoked admin's.
- Deletions wait for a confirmed round. A stale sibling can briefly reference a payload a confirmed round erased: readers see *Unavailable* until that sibling's own confirm fails and it re-merges.
- `NODE_RETAIN` counts checkpoints, so a device building on a head more than `NODE_RETAIN` rounds old may reference nodes another device has collected. Its confirm then fails and it rebuilds on the live head.

---

## One-paragraph reference description

Coulomb is a decentralized, static-hostable, authenticated synchronization and derivation substrate. A stable identity directly authenticates its current authority against immutable genesis, and independently authorized devices publish signed append-only commits carrying create/edit/delete operations over owner-scoped entity IDs. An authorized checkpoint publisher signs the roots of content-defined authenticated trees (the current archive and generic indexes) together with the exact writer frontier they cover, enabling verifiable, complete range queries and selective synchronization without traversing historical commits. Each repository explicitly chooses external sources and preserves their origin proofs without recursive fetching. Stable IDs can resolve to authenticated tombstones after owners erase content, changing the archive root without requiring permanent payload retention. A single incremental build engine derives trees, packs, feeds, and static pages, invalidating only affected results and preserving strict no-op behavior for unchanged outputs.
