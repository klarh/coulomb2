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
- Recovery-key rotation is a later extension: Appendix C.P proposes user-defined, pre-rotated recovery policies.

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

Notifications only *hint* at new heads, and relays and mirrors speed up transfer while keeping origin proofs. Neither is needed for correctness. Appendix C.L arranges these, and the live services of C.B.9, into layers that can be deployed separately.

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
| `0x02` | key / sig | Ed25519 + ML-DSA-65 hybrid | 4 + 32 + 1952 / 64 + 3309 |

So a v1 `Digest` is 33 bytes, `PublicKey` 33 bytes, `Signature` 65 bytes. Verifiers reject unknown codes and wrong lengths.

A `0x02` key is a 4-byte *light mask* (bits over `crypto.LIGHT_DOMAINS`, an append-only list of
signature domains), the Ed25519 key, and the ML-DSA-65 key (FIPS 204, from the same 32-byte seed:
`SHAKE256("coulomb-mldsa65/v1" 0x00 || seed)`). Its signature is both: Ed25519 and ML-DSA over
`"coulomb-sig/v2" 0x00 domain 0x00 cbor(body)` (ML-DSA context `"coulomb-sig/v2"`), and both
must verify. For a domain in its mask the key may instead sign with its Ed25519 half alone, as a
`0x01` signature over the v1 message. Domains outside `LIGHT_DOMAINS` (identity records:
genesis, authority, admin certs, recovery, devkeys, box proposals) always need the hybrid. The
mask is part of the key, so whoever publishes the key fixes it, and changing it is a new key.
An identity's keys follow one preset (`suites.SIGN_PRESETS`: `classic`, `standard`, `all`);
devices that join copy the controller's kind; `Repo.set_signing` moves an identity (new keys,
through a recovery event). SHA-256 and Ed25519 are chosen because they are native to WebCrypto (browser verification without WASM) and to every language stdlib/libsodium.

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
    ? "device": PublicKey,                   # the same device's publisher/admin key (C.R)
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
4. Writers/publishers sorted, unique, well-formed; locations are `https://`; or, for development and trying things out, `file:` or plain
   `http://` to this machine or a private network (localhost, RFC 1918 and Tailscale's 100.64/10
   addresses, `.local`/`.lan`/`.internal`/`.home.arpa` names). What a location serves verifies
   itself, and such addresses aren't reachable from the internet.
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

**The open commit (v6).** Writes between two publishes share one commit: until a commit can have left the device, the writer *amends* it (same `seq` and `prev`, more ops, signed again) instead of starting the next one. It is sealed (never signed again) when `build()` runs (a checkpoint may cover it), when `publish()` runs, and when `push_round` starts. The seal is kept next to the writer key (`writer.cbor`: `{"wid", "seq", "open"?}`), with the same write-ahead rule as the signed seq, so a lost index can't reopen it. Only a version nothing has seen is ever replaced, so this is not equivocation. An open commit takes at most `OPEN_MAX = 64` ops. Store config `coalesce = false` restores a commit per write.

## II.7 Authenticated ordered maps ("trees")

Archive and all indexes are **content-defined B-trees** (prolly-tree family): history-independent (the same key/value set always yields the same root, independent of insertion order — required for invariant 9), O(log n) node changes per update, static-hostable as immutable content-addressed nodes, and range/non-membership proofs are simply *the nodes visited*.

**Keys** are byte strings ordered bytewise. Composite keys use the ordered tuple encoding (§II.8). **Values** are arbitrary CBOR.

**Nodes:**

```python
Leaf  = [0, [[shared, rest, value], ...]]                  # keys strictly increasing
Inner = [L, [[shared, rest, child_digest, count], ...]]    # L >= 1
node_digest = tagged_hash(alg, "tree-node", cbor(node))
```

Keys are **front-coded** (v6): an entry's key is the previous entry's first `shared` bytes followed by `rest` (the first entry has `shared = 0`). `shared` must be the longest common prefix, so each node has exactly one encoding. Sorted keys in one node share long prefixes (a type and the high bytes of a time; an owner), now stored once per node rather than per entry. The first key of an inner entry is the smallest key in the child subtree; `count` is the number of leaf entries under it (enables counts and offset paging).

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
    "handles": {handle: IdentityId, ...},          # optional; what @handles in the text meant (each also a mention link)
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

**Mentions** (core, `coulomb.mentions`; any record type). A mention is the `mention` link, so
it is indexed under the person: their apps find it with a range read, `mentions(iid)` answers
it, and it notifies them. Text that says `@bob` also carries the core field
`"handles": {handle: identity}`, recording whom the author's app meant when it was written. The
text then keeps pointing at that person after either of them renames, and an edit keeps it.
`@c1i…` names an identity outright. The repo refuses a `handles` entry that isn't also a
`mention` link, so the index is never missing one. The author's app resolves a handle among
the people it knows: itself, the people it follows, and on a hosted server, the sites on that
host. A person answers to their site's name (the last path segment, or the host's first label)
and to their display name without spaces or punctuation. Only a unique match counts. Each
projection renders mentions its own way; the microblog links them to the person's site.

Mentions aren't tags with an `@`, for three reasons. A mention targets an identity, while names
collide and change. Its index is keyed by the person, who is notified and can find it. And
notices are what get abused, so they need their own rel to mute or limit.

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
| `coulomb/w/<writer>/c/<seq>.cbor` | Commit (the unsealed tail; see below) | immutable |
| `coulomb/n/<sh>/<d>` | tree node | immutable |
| `coulomb/o/<sh>/<d>` | record/blob bytes (owner = this identity); records of sealed history live in record packs only | content-immutable, **removable** · short max-age |
| `coulomb/p/<d>.cbor` | pack | immutable |
| `coulomb/p/catalog.cbor` | pack catalog (derived, unsigned hint) | mutable |
| `coulomb/retired/<d>.cbor` | RetiredWriters link (named by the authority) | immutable |
| `coulomb/src/<b32 IdentityId>/…` | imported evidence: envelope snapshot, checkpoints, nodes, objects (same sub-layout) | as above |
| anything else | derived HTML/feeds/assets | per app |

Clients add a cache-busting query on mutable paths when hosts ignore cache headers. Object URLs never serve tombstones: deletion status comes **only** from the archive. A removed object returns 404 ⇒ *Unavailable* unless the archive says deleted.

**Pack:** `zlib(cbor({"t": "coulomb.pack", "items": [[kind, bytes], ...]}))` with kind ∈ `node | commit | record | blob | checkpoint | envelope`, named by the hash of the bytes served. Compression is applied to the whole pack because many small, similar items compress well together, where alone they don't. Each item self-verifies by recomputing its digest; a pack adds no authority. **Catalog:** `{"t": "coulomb.catalog", "packs": [{"d": Digest, "size", "writer", "from", "to"} | {"d", "size", "view", "kind": "snapshot" | "delta" | "records", "seq", "base"?, "first"?, "last"?}]}`. It lets history catch-up and cold start fetch a few packs instead of many small files.

**History is stored once (v6).** Once a commit block (`COMMIT_BLOCK = 64` commits of one writer) is sealed into its immutable commit pack, the block's loose commit files are removed. So are the loose files of the records its ops introduced, which a record pack (a content-defined run over record ids) now holds. Only the newest, unsealed block and its records stay loose, for readers that fetch just them. A reader missing a loose file looks it up in the catalog: by `[from, to]` for a commit, by `[first, last]` for a record. It fetches that pack, and the item verifies itself as before. The device's own folder works the same way (`Store.packed_commit` / `packed_record`), and so does `rebuild_index`. Erased bytes still go at once: a record pack holding one is dropped immediately and its run repacked.

**Grace period.** Files that are folded into packs or replaced are removed only after `grace_ms` (default 24 h; store config). These are loose history, superseded node and record packs, and checkpoints whose nodes left retention. Until then, a reader holding the previous catalog still finds them. Pending removals are kept in the `deferred` table and reaped by `build()`. On git targets, removing a file doesn't free space (history keeps it), but packs are added there anyway, so the repository grows no faster than before.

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
    if read sub.id's identity within IDENTITY_EVERY_MS (1 h):       # most checks: the head alone
        cp = head that verifies against the held authority; on any failure (incl. a cp["auth"]
             newer than held) fall through and read the identity as below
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

**Reading the identity.** A checkpoint names the authority it was signed under (`auth`: generation, revision, digest), so a reader that read an identity within the last hour checks only the head against the authority it holds. An unchanged site then costs one request per check. A head signed under a newer authority (a device added, a location changed) has the identity read in the same sync. The hourly re-read bounds how late a reader learns of a removed device or a move.

**Evolving locations.** An identity has any number of canonical locations, in order of preference, and any admin device can change them with a new authority revision. Readers try the locations of the newest authority they've verified before their own hints (e.g. the address they followed). A location that lags (a mirror catching up) or serves no checkpoint is skipped in favor of the next one. To move, the owner adds the new address, makes it primary, then retires the old one while still publishing there. The old copy then carries an authority that lists only the new addresses. A reader who arrives through the old link verifies that authority, sees it was found at an address no longer listed, and re-fetches the identity from the listed ones. Once readers have seen the move, the old address can go stale or disappear.

`selections` forms in v1: `{"map": "links", "prefix": ckey(...)}`, `{"map": "time", "prefix": ...}`, `"all"` (whole archive). History-mode subscriptions additionally fetch commits/packs per writer.

## II.14 Keys and devices (prototype)

- `coulomb init` generates genesis with `n` recovery keys and threshold `k` (default 1-of-1 for dev; recommend 2-of-3), a controller key, and a first writer + publisher grant on the same device. Recovery secrets are exported to files the user is told to move offline.
- Adding a device: the new device generates a writer key and a device key, and prints a request (b32 CBOR). Any admin device runs `coulomb device-grant <request>`, which grants the writer plus a `mine` publisher for the device key and publishes a new authority revision. To make the new device an admin too, the controller signs an `AdminCert` for its device key (`coulomb admin-cert <request>`), and the device installs it (`coulomb admin-install`). `init` makes the first device an admin as well as the controller.
- Which devices hold which secrets, the `"box": false` grant field, and the three vault tiers (everyday, private, controller) are in C.K.
- Secret keys are sealed at rest (`coulomb.vault`: encrypt-then-MAC under a device master key). The app keeps the master key in the platform keystore (Android Keystore, iOS Keychain, desktop keyring), or derives it from a passphrase in a browser. The command line derives it from a passphrase (PBKDF2-SHA256; salt and work factor in `keys.kdf`). `--plaintext` keeps them unencrypted, for development only.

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
| Secret key storage | **decided:** sealed (`coulomb.vault`) under a keystore- or passphrase-derived master key, in the app and the CLI (II.14) | — |
| Recovery-key rotation | not supported (new identity); recovery itself works (`take_over`, C.R) | specified: pre-rotated user-defined recovery policies and resets (C.P) |
| Private data (follows, mutes, drafts) and direct messages | **implemented (C.B):** private follows by default, mutes and drafts in the personal box; messages on PQXDH and the Double Ratchet (static tier); inbox, prekey, witness and sequencer services; MLS groups; the box backup key | external review (C.B.10 step 7) before messages are offered to anyone |
| Multiple competing publishers per view | **decided (v4, C.D):** every device publishes `mine` by pull-bump-push; siblings are tolerated; confirmation guarantees convergence. `full` stays with the publishers its scope names | — |
| Notification/inbox for unknown repliers | messages: an identity's inbox takes message requests from strangers (C.B.9); public replies stay follow-based | query services (C.A) |
| Push and low latency | **implemented (C.L), layers 1–3:** wake-ups, guarantees, fast transfer; layer 4 (query) designed in C.A | — |
| Replies, reactions, edits in messages and posts | **implemented (C.V)** | read receipts with C.L |
| Encrypted/private messages | **implemented (C.B.7, C.B.9)** | external review |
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

Commits and records are not dropped just because they left the current file set: only explicit erasure removes objects, and sealed history moves into packs (§II.11). Tree nodes, checkpoints and packs are derived: nodes reachable from the last `NODE_RETAIN = 3` checkpoints of each view stay hosted, and older checkpoints are removed after the grace period (so readers mid-sync across a head change still find them). Own nodes are reference-counted (parents + pins from cached and retained roots); `build()` collects the ones that reach zero, in O(garbage), and the deletions reach hosts through the publish journal. Derived app files (HTML) are deleted when they vanish. `Repo.publishable(path)` decides which device may publish which path: immutable content from anyone, a mutable head only from its producer.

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

**Since built:** a GitHub-API publish target (`transport.GitHubTarget`), node packs for `full`
views (`pack`: view snapshots and deltas), passphrase-protected key storage (`coulomb.vault`),
recovery-key rotation (C.P.2's pre-rotated policies) and encrypted messages (C.B).

**Still not implemented:** HTTP range reads.

## C.F — Files as the source of truth; work proportional to change

**Layout.** Everything that matters is a file at its published path: identity, writer commits and heads, objects, own tree nodes, checkpoints and view heads, packs and catalog, rendered site files. Imported evidence lives under `coulomb/src/<id>/…` (their signed head, the nodes we verified, their records). This is exactly what we publish, so a device directory *is* a partial clone of a location. Any subset is valid, because everything is content-addressed or signed, and anything missing can be fetched from a location at the same path. Device-private data (engine values, the subscription list) lives in `cache/`.

**SQLite is an accelerator.** `index.sqlite` holds rows that point into the files (entities, emissions, commit and op rows, node refcounts, the publish journal, engine memos and deps). `Repo.rebuild_index()` recreates it from files alone, with no network:
- own state is refolded from our signed commits and records;
- node refcounts are recounted from the retained checkpoints;
- imported state is re-verified by running `sync_source` against a fetcher that serves our own evidence (`LocalEvidence`).

The test compares entities, emissions, roots and node refcounts before and after, and checks that the next build signs nothing new. Engine memos are a cache and are not recovered.

Device state that no file of the repository says is files of the device's own, not index rows: subscriptions (with their `private` flag, which a rebuild keeps), and what apps keep through `Store.state` (`cache/device/`: how far posts were syndicated, a follow's time window, when notifications were last seen). With the device's everyday vault these files are sealed and named by a keyed hash of their names, so neither a value nor an id in a name (whom a follow's window is for) is in the clear; files kept in the clear before are sealed when first read. What's private of a device's state is in the private tier instead: `Items.state` (C.X.2). `meta` holds only what a rebuild works out again. The private tier's items are files the same way (C.X.2).

**Files survive a crash before the index points at them** (`coulomb/durable.py`). A file is written beside its place, flushed, renamed over it, and its directory flushed, so a power cut leaves the old file or the new one, whole. A store transaction's files are held in memory (its own reads see them), written when it commits and before SQLite's COMMIT, and dropped if it rolls back. Many files in one transaction (Linux: 24 or more) are made durable with two flushes of the whole filesystem (`syncfs`: after the temporary files, after the renames) instead of two per file. Engine memo values are written without flushes: content-addressed, a lost or cut-short one is computed again. A private item file that doesn't open is left in place, reported (`Items.damaged`), and not indexed. Messaging's receive commits once per pass. Cost, on an SSD with btrfs: about 4 ms for a transaction of a few files, roughly what SQLite's own commit costs.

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

**Adding a device with one code** (`coulomb/pairing.py`, the app's Devices → Add a device; tests
in `tests/test_add_device.py`).
- **The code:** an admin device makes an add-device code holding the identity, the home
  destination's site address, the home destination with what it needs to publish, and a fresh
  32-byte pairing key. A content host needs no credentials; a GitHub token or S3 secret does
  ride along. The code is shown once and works for an hour. The pairing key is kept sealed with
  the destination secrets.
- **Joining:** the new device pastes it (`Client.join_with_code`) and joins as before
  (`Repo.join`). With no other input, it sends its device request back sealed under the pairing
  key: an unsigned submission to the identity's own inbox, which only its devices read. Without
  an inbox, or if the inbox is unreachable, the request is shown for pasting, as before.
- **A GitHub home with no inbox (2026-12-27):** the two devices leave each other notes on the
  repository's `coulomb-pairing` branch (`Profile._mailbox`), read and written through the API
  with the token the code carries, so no Pages build and no CDN stands between them. The new
  device writes `<pairing id>.request`, the request sealed under the pairing key; the admin device
  reads it while the code is open (at most every 5 s: two API calls a read) and shows it as from an
  inbox. Approving publishes the grant at once rather than with the next batch, then writes
  `<pairing id>.grant` (sealed: the admin certificate, or only "done") and removes the request. The
  new device picks the note up after it sees the grant (at the next tick if open, else when next
  opened: nothing needs to stay open), installs the certificate and removes the note, and the
  branch with it once it's empty (`GitHubTarget.drop`).
  - **Public, so sealed:** the branch is as public as the repository. Everything on it is sealed
    with the pairing key, which only the code holds; the file names are the key's hash. The token
    never leaves the code (a test checks no blob on GitHub holds it). The branch starts as an
    orphan commit, so it carries none of the site's files or workflows (a push runs no Actions).
  - **Fallbacks:** the code, the request and an unsent certificate are kept on each device, so a
    reload or restart shows them again; where the branch can't be reached, both are pasted as
    before (Devices → "Or paste what it shows", "Manage devices from here").
- **Approving:**
  - The admin device picks pairing items out of its inbox; the message reader sets them aside
    (`st["pair_inbox"]`) instead of treating them as messages.
  - It shows the new device's label and three check words (a hash of the request); the new
    device shows the same words.
  - **Emoji instead of words, optionally:** a button on either screen swaps the words for seven
    emoji from Matrix's 64-emoji verification table, each with its name. The emoji come from a
    separate hash of the same request (42 bits; the words carry 60), and the choice holds for the
    session.
  - Granting takes one tap, with the admin and history choices made with the code.
  - An admin certificate goes back sealed the same way; the new device installs it once it's
    granted.
- **Security:** the code grants nothing by itself. A request is granted only by a person on an
  admin device who has compared the words. Someone holding a leaked code can only submit a
  request, which the words expose, but does get any credentials it carries.
- **The new device's waiting screen** checks every few seconds and moves on once granted.
- **A QR code** of the add-device code shows above its text (`coulomb_app/qr.py`, a pure-Python
  encoder, level M; the code in capitals, so alphanumeric mode: a code with a GitHub token is
  version 15). A phone's camera app reads it, and the text it finds is pasted into setup; codes
  are accepted in either case. The app doesn't scan QR codes itself yet.

**A round** (`Repo.sync_publish(fetcher, target, render=None)`, the steps of §10):
1. Push own commits/objects and the own writer head.
2. Read the live `mine` head *H* and pull every writer above our coverage.
3. If *H* isn't our own latest checkpoint, **merge** it (below).
4. Build: fold, trees, checkpoint (`seq = max(H.seq, ours) + 1`, `prev = H`, frontier ≥ *H*'s).
5. `render(repo)`: the app writes its changed pages.
6. Put immutable files, then pages, then the head. The head write is a compare-and-swap when the target has `put_if` (`DirTarget` with a lock file, `S3Target` with `If-Match`/`If-None-Match`). A `GitTarget` push that's rejected resets to the remote and counts as a lost race.
7. Confirm by re-reading the head and all writer heads. A lost race, a foreign head, or a writer head ahead of our frontier means another round, with jittered backoff and at most `max_rounds`.
8. After a confirmed round: deferred deletions (erasure, collected nodes, vanished pages, obsolete packs), and the target cursor advances. Until then a target's journal is replayed in full on the next round; puts are idempotent. A `one_commit` target (`GitHubTarget`: each commit is a Pages build) has its round's files in one commit, and its confirmed deletions recorded (store meta `deletes_owed:<target>`) and staged into the next round's commit, a path made again meanwhile left alone: one commit a post, none while idle.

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

## C.R — Revoking devices, recovery, and the recovery key

**Revoking a device.** `WriterGrant` gains an optional `device`: the same device's
publisher/admin key, recorded when the device is granted. With it, `revoke_device(wid)`
revokes a device completely in one authority revision:
- its writer ends at an exact terminal commit;
- its publisher grant goes;
- its key joins `revoked`.

The terminal must be the device's latest *published* commit. Ending it at what the revoking
device happened to hold would silently drop posts it had published, so the app pulls first.

A publish round then meets the revoked device's last head on the location. That head no
longer verifies: its signer isn't a publisher any more. A round treats a head whose signer
is a revoked key, or the `device` of an ended writer, as **superseded**:
- it is the compare-and-swap expectation and is overwritten;
- it is never merged. Everything of its we accept was already pulled, up to the writer's
  terminal, so nothing is lost.

Any other unverifiable head still fails the round. The revoked device's own rounds stop
with `DeviceRevoked`, which is final, not retried.

**Recovery (`take_over`).** The controller key lives on the device the identity was
created on. If that device is lost, the recovery key(s) certify a new controller in
generation `gen + 1`. The authority of that generation:
- makes the recovering device the only publisher;
- ends every other active writer at its latest published commit (the device bootstraps
  and pulls first);
- voids old admin certs and the old controller automatically: they belong to the old
  generation.

Verification stays constant-depth: genesis, then the controller cert, then the authority.
A device that only has the identity ID, a location and the recovery key can do this from
nothing (`Client.recover`): join, bootstrap, take over. The old controller can still sign
generation-`gen` authorities. Clients that saw `gen + 1` reject them as a rollback; first
contact is the usual limit (§3).

**Why rotating the recovery key is still open.** The recovery keys are in the genesis, and
the identity ID is the genesis's hash, so they can't be replaced in place. C.P proposes a
replacement: pre-rotated, user-defined recovery policies.

## C.P — Recovery policies (partly implemented)

**Status.**
- **Implemented:** C.P.1 policies (shares, locations, controller, thresholds; `Delayed` not
  yet), C.P.2 pre-rotation, and C.P.3 per-event location checks.
  - **Device warnings** (2026-12-27): a device that publishes checks, once a day after a
    confirmed round, every factor location of the newest recovery event's policy and of the
    unused one (only the device that made a policy knows its locations: it's sealed to its
    shares, so `keys["factors"]` keeps them). One that is unreachable, serves nothing, another
    identity, an older chain or a different one is reported (`Repo.factor_problems`): the CLI
    prints it after publishing, and the apps show it under Settings → Sign-in → Recovery.
  - Code: `coulomb/identity.py` (policies, the chain, verification) and
    `sync.served_by` (fetching factor locations, disputes).
  - Each policy is sealed to its shares, so a share alone finds it. It is sealed with the
    vault construction until C.B.1's suite lands.
- **Not yet:**
  - **First contact with a lapsed location:** a lapsed factor location still fails, which is
    the safe direction.
  - C.P.4 delays, C.P.5 resets, and the app's policy editor.


**Premise.** Ownership of an identity ultimately rests on a canonical location its owner
controls. For first contact, "who is alice.example" is answered by whoever controls
alice.example. No signature can replace that. Keys provide continuity:
- readers who already follow keep following across host changes;
- content verifies wherever it is mirrored;
- a compromised host can withhold or replay, but not forge.

Recovery restores that continuity when devices are lost. It is rare, and it needs
information the owner brings in out of band. Everything below is either recovery done that
way, or damage control when ownership of a location was lost (§C.P.5).

The separate controller key stays (§3). Recovery certifies a new controller generation as
now. Only what authorizes recovery changes: a fixed set of genesis keys becomes a
**policy** that the owner chooses and can change.

### C.P.1 Policies

A policy is a small threshold tree. Each leaf is a factor:

```python
Policy = Share | Location | Controller | Threshold | Delayed
Share      = {"share": PublicKey}           # proved by a signature over the event
Location   = {"location": text_url}         # proved by the location serving the event (C.P.3)
Controller = {"controller": True}           # proved by the current generation's controller signature
Threshold  = {"k": int, "of": [Policy, ...]}          # 1 <= k <= len(of); "all" is k = len(of)
Delayed    = {"after_days": int, "policy": Policy}    # effective only after a quiet period (C.P.4)
```

Limits: depth ≤ 4, at most 16 leaves, and at most 8 locations. Verification cost is
therefore bounded, independent of history.

Examples, all of them legitimate choices with different costs and trust:

```text
# personal domain and GitHub, both required, plus 2 of 3 shares
all( all(location mspells.me, location klarh.github.io), 2-of(A, B, C) )

# the same, but losing one domain doesn't make recovery impossible
all( 1-of(location mspells.me, location klarh.github.io), 2-of(A, B, C) )

# strict, with a slow fallback if a domain is gone
1-of( all(location mspells.me, location klarh.github.io, 2-of(A, B, C)),
      after 30 days: all(1-of(locations...), 2-of(A, B, C)) )

# "I don't trust any host": shares only
3-of(A, B, C, D, E)

# "I'll forget my shares": the devices' controller can reset recovery, slowly
1-of( 2-of(A, B, C), after 30 days: controller )
```

**The app explains a policy instead of enforcing taste.** It computes the policy's minimal
satisfying sets and shows them in plain language, for example "Anyone who gets A and B
*and* can publish to klarh.github.io can take over this identity". It warns about:
- a set that needs only one share;
- a set that contains only locations (a host takeover is then an identity takeover);
- a set that sits on a single place, such as every share stored on one machine. The app
  can't know where shares are stored, so this is phrased as advice when the shares are
  shown.

The app ships presets for the common cases. Where the user keeps their shares is up to
them: the app warns, and nothing more.

### C.P.2 Pre-rotation

A policy is never published before it is used, only its hash:

```text
genesis:          next = H(cbor(P1))                # P1's keys and locations stay private
recovery event n: { "id", "n", "policy": P_n,        # reveals P_n: must hash to the previous `next`
                    "controller": PublicKey,         # the new controller generation
                    "next": H(cbor(P_{n+1})),        # commits to the next policy
                    "at": int,
                    "sigs": [[leaf_index, Signature], ...] }   # domain "recovery", over the body
```

- **One use per policy.** Each policy authorizes exactly one event, and that event names
  its successor. A share that has been used is dead. A copy of it found later can only
  produce a *sibling* at a position already taken, which readers that saw the original
  reject as a conflict.
- **Rotation is recovery with nothing broken.** If one factor might be exposed, the owner
  uses the policy once, at a calm moment, to move to a new one. Changing the policy itself
  (dropping a lapsed domain, distrusting GitHub, adding shares) is the same event: it must
  satisfy the old policy.
- **Remaining risk:** an attacker who satisfies the *current, unused* policy wins the race.
  Choosing a policy is choosing how hard that is.

### C.P.3 Verifying location factors: per event, not just the head

A location factor is proved by publication. The event must be served, byte-identical, at
`<location>coulomb/recovery/<n>.cbor`. A host cannot hold a secret, so control of
publishing is the factor. Share and controller factors are signatures and verify anywhere.

**When locations are checked.** It is tempting to check locations only for the newest
event, so that dropping a domain years later doesn't break old history. That is unsafe.
Take an attacker with shares A and B but neither of your hosts:
- They forge event n+1 from your policy, signed by A and B. Its location factors are unmet,
  but under head-only checking nothing looks at them.
- Event n+1 commits to *their* policy, which lists *their* host.
- Event n+2 satisfies that policy at their host, so the head checks out.

So every event's location factors are checked, against the policy that event reveals:

- **Followers (incremental).** A reader that already holds events up to n fetches n+1 from
  each factor location named in P_{n+1}, as it accepts the event, and evaluates the whole
  policy. A location that serves a **different** event at position n+1 is a contradiction:
  the identity is frozen and shown as disputed (C.P.5).
- **First contact (the whole chain at once).** Shares are checked across every event. For
  each event's location factors, every factor location is fetched:
  - one serving the same event counts as satisfying;
  - one serving a different event is a contradiction;
  - one that is unreachable or serves nothing is **lapsed**. It neither satisfies nor
    contradicts. For past events only, a lapsed location counts as satisfied: it was
    checked by whoever followed at the time, and expired domains must not erase history.
    A reader's witness (C.B.9) that signed an observation of the event at that location
    makes this explicit instead of assumed.

  The newest event's policy must be satisfied by locations that actually serve it.
- **What this costs.** A lapsed factor location silently weakens the policy for first
  contact. A 2-of-2 policy with one domain lapsed behaves like 1-of-2 against an attacker
  who can also make a reader see their chain. The owner's devices check that every factor
  location in the current policy still serves the chain on each publish round. When one
  doesn't, they warn: "mspells.me no longer serves your identity: rotate your recovery
  policy without it."

Followers re-fetch per event only on a generation change, which is rare. First contact
costs one fetch per factor location per recovery event, so a few requests over an
identity's lifetime.

### C.P.4 Delays

A `Delayed` branch makes an event **pending** until `at + after_days`:
- **Readers.** They keep the previous generation and show "recovery pending until <date>".
- **Cancelling.** A pending event is cancelled if, before the deadline, a reader sees a
  `cancel` naming its digest, published at any factor location of the current policy and
  signed by the current controller or by a non-revoked admin of the current generation. A
  pending event is also overridden by a competing event at the same position that
  satisfies a branch without delay.
- **Clock skew.** Readers use their own clock with a margin of one day.

A delay protects users whose devices are still alive. They see the pending event on their
next publish round and cancel it. It does nothing once every device is gone, which is the
case where the owner wants the recovery to happen anyway.

### C.P.5 Reset: re-trusting an identity at the same location

Some owners will lose enough factors that their policy can never be satisfied again. Their
honest move is a new identity at the same location. The protocol can't tell that apart from
someone else taking over the location, so it doesn't try: the reader decides, with clear
information.

- **Publishing.** The new identity is published at the location as usual. It may also
  publish `coulomb/reset.cbor`, signed by the *new* identity: `{"previous": c1i…old,
  "at": …, "note": text}`. It's only a claim, since the old keys can't sign anything.
- **Readers following the old identity** find that the location now serves a different
  identity, or a reset statement. They never switch automatically: a host hijacker would
  do exactly that. Instead:
  - The old identity is shown as **disputed**. The profile gets warning styling: "This
    address now presents a different identity. People do this after losing their keys,
    and so do people who take over a site."
  - **"Trust the new identity"** follows the new ID at the same location, marks the old
    one superseded, and keeps its posts, labelled.
  - **"Keep the old one"** keeps following the old identity at its remaining addresses,
    if any.
- **First-contact readers** see the new identity's profile with a notice for a period
  ("this address changed identity on <date>"), driven by the reset statement.
- **Recorded with the follow.** A reader that re-trusts records it with its follow
  (`"replaces": c1i…old`). That record is as private as the reader's follows are. Only a
  reader who publishes their follows also shows others who vouched for the switch.
  Nothing in recovery or reset depends on follows being public.
- **Disputes.** The same disputed state covers conflicts from C.P.3: two valid chains at
  your factor locations. That is a manual decision, never an automatic one.

### C.P.7 Self-recovery: a lost recovery key, the controller still held (implemented)

An owner who still holds the controller but has lost the recovery key can replace the
commitment without it. A **self-recovery** event takes a recovery event's place in the chain:
`{"t": "coulomb.self-recovery", "id", "n", "prev", "controller", "next", "sealed", "at", "sig"}`,
signed by the current controller (domain `self-recovery`). It names the next controller and
commits to a new policy, as a recovery does.

- **Readers accept it, marked unchecked.** `VerifiedAuthority.unchecked` lists the
  self-recoveries in the chain. Everything descended from one is unchecked until each reader
  decides; a later proper recovery with the self-declared key doesn't change that.
- **The original key wins.** A reader remembers the first self-recovery it holds (the
  *anchor*: its position and `prev`, in `last_seen`). A chain whose event at that position is
  a proper recovery with the same `prev`, meeting the commitment the self-recovery replaced,
  is accepted even at a lower generation: the owner who finds their old key, or who never lost
  it, takes the identity back from whoever held the controller. A reader holding the owner's
  chain refuses the self-recovered one as a conflict.
- **What readers are shown.** Each store records when it first saw the latest self-recovery
  (its own clock, never the event's `at`, which its signer chose). The app marks the person:
  a red outline on their picture and name, and on their profile the evidence ("recovered on
  <date> without their recovery key") and *Trust it*, kept per reader. Those who follow them
  see it until they trust it. Others see it until both a number of days and a number of posts
  have passed (server config); posts count at most once per gap, as this store saw them
  arrive, so a burst after months of silence counts once.
- **Staff.** A staff member recovered this way has no powers until an owner trusts the
  recovery for the server (logged); only if the operator chooses, also once it fades.
- **The cost.** Whoever finds the original key later can still use it: the genesis only ever
  committed to that key.

### C.P.8 A server standing in (implemented: coulomb_app.standin)

A sign-up choice on hosted servers. The policy is any one of two keys, the person's and the
server's, and the server keeps a copy of the key the password unlocks; both sealed to a key
derived from its service key. An owner or admin starts a reset (logged); it takes effect after
a wait (3 days by default) during which the account's pages say so and can cancel it. Its
one-time link sets a new password, and the server's key makes a proper recovery: readers see
an ordinary recovery. The cost is plain: whoever holds the server's disk and key can open the
account. Recovery may change the shape of the next policy (`shares`), which is how an account
turns this on (with its recovery key) or off (with its password).

### C.P.9 A forgotten password (implemented: coulomb_app.forgot, coulomb_app.passkeys)

On hosted servers the password unlocks the account's key, so a forgotten one is a key to hand
over, not a recovery: nothing here touches the identity.

- **Passkeys.** Added from Settings → Sign-in, only within minutes of signing in (a stolen
  session can't make itself a lasting way in). With the PRF extension, a key derived from the
  passkey's secret wraps a copy of the account's key, kept beside it; signing in with the
  passkey opens it, and a new password can then be set without the old. Without PRF, a passkey
  signs in only where the server stands in (C.P.8).
- **A device still signed in approves.** /app/forgot makes a request; every page of the
  account shows it, and approving takes the 6-digit code the asking browser shows (never
  blindly; five wrong and it's over). The key is then handed to that browser, sealed, for a
  few minutes.
- **Email** (optional: an SMTP relay the operator sets). An address given at sign-up or in
  Settings is confirmed by a link. For an account the server stands in for, a request mails a
  reset link that takes effect a day later (configurable), cancellable from the account.
- **The admins.** A request may carry a message; Moderation → Resets lists it with the
  account's address and its note to the admins.

### C.P.6 What changes

- **Genesis:** `recovery: {keys, k}` becomes `next: H(policy)`.
- **Recovery:** `ControllerCert` is replaced by a chain of recovery events. Verification
  depth is constant in authority changes and linear in recovery events, which are rare.
  This relaxes §0 deliberately.
- **Readers:** they remember the recovery position they've seen, add the location fetches
  of C.P.3, and gain the disputed and pending states.
- **App:**
  - policy presets and the minimal-set explanation;
  - setup and rotation flows that print the new shares;
  - a health check on factor locations;
  - the disputed and reset UI.
- **No migration.** No identity exists yet, so the genesis format just changes.
- **Order of work:** C.P is step 1 of C.B.10, because it changes the genesis. The box backup
  key (C.B.2) is offered in the same setup and rotation flows as the recovery shares.

## C.B — Sealed records, the personal box, and direct messages (implemented; external review pending)

**Premise.** Some data must follow an identity across its devices without being public:
- who it follows (public following becomes optional);
- mutes and blocks;
- read markers and drafts;
- the reset decisions of C.P.5.

Messages to other people need the same envelope, with stronger guarantees. Both are
**sealed records**: one record format, one way of finding them, and one boundary keeping
them out of anything published. The key that opens a record is delivered in one of two
ways:

| | Personal box | Direct messages |
|---|---|---|
| Addressed to | your own identity | other identities, and your own other devices |
| Key delivery | HPKE to the identity's long-lived box key | ratcheted sessions between devices |
| Goal | every device of yours, now and later, can read it | forward secrecy and healing after compromise |

The box is meant to persist across devices, so forward secrecy is the wrong goal for it.
Messages are the opposite.

**Two tiers.** Everything works on static hosting alone: that is the **static tier**, and
it is complete. An identity may also list **live services** (C.B.9) that add guarantees
static files can't give.

> **Invariant.** A live service is never trusted for confidentiality or authenticity. If a
> service is absent, broken or malicious, the guarantees are those of the static tier, never
> less. A service can only make things unavailable.

This is the doc's rule for accelerators (§0: "push services, mirrors … are optional
accelerators") applied to privacy.

**Why the bar is high.** In the static tier every ciphertext is published and may be
archived forever. Anyone can collect it all today, so two properties are required from the
first version:
- **Post-quantum key establishment**, against "harvest now, decrypt later".
- **Forward secrecy for messages**: a key stolen later must not open old messages.

### C.B.1 Primitives

**Status: implemented.**
- **Modules:** `coulomb/x25519.py`, `chacha.py`, `mlkem.py`, and `hpke.py` (HKDF, X-Wing,
  HPKE base mode).
- **Tests:** `tests/test_primitives.py` checks the RFC 7748, RFC 8439 and RFC 5869 vectors.
  Pure-Python ML-KEM-768 agrees with `cryptography`'s in every direction, including implicit
  rejection. HPKE with X-Wing interoperates both ways with `cryptography`'s native
  "MLKEM768-X25519" HPKE, which pins the combiner and the key schedule.
- **Still to do before the external review:** check against the X-Wing draft's own test
  vectors, which also cover seed expansion, and run the pure-Python paths under Pyodide.


One suite is defined, `suite = 1`. Every sealed object names its suite, so a later suite
can be added without ambiguity.

**Suites side by side (`coulomb/suites.py`).** A suite is pinned where a conversation
starts (a DM record, a static or MLS group, a circle's roster, the box key) and never
changes there. A later suite arrives as a new conversation that the old one names as its
successor; what is already sealed is never resealed.
- **States.** A suite this code knows is *active* (new conversations may use it) or
  *read-only* (what's sealed with it opens; nothing new is sealed, e.g. once found weak).
  Any other suite is unknown: newer than this code ("update to read it") or retired from
  it (an older release opens it and exports it, below).
- **Choosing.** Each device lists the suites it can seal with in its `devkeys`
  (`"suites"`; absent means `[1]`). A new conversation takes the newest suite all its
  members' devices and this one share, or refuses: someone needs to update.
- **Identity doesn't depend on it.** An authority whose box key is a suite this code
  doesn't know still verifies (`identity.check_box_key`); sealing to it is what fails.
- **Opened stays opened.** Plaintext lands in the device's sealed private items when it's
  opened, so an old suite is needed only for what nobody has opened yet.
- **Frozen.** A released suite's code doesn't change. `tests/vectors/suite1.cbor` holds
  records sealed once with suite 1 (box, own box, circle, blob, vault, HPKE, ratchet, MLS
  welcome and message), and `tests/test_suites.py` opens them. A new suite gets its own
  recording. (The successor message itself lands with the second suite.)

**Archives (`coulomb_app/archive.py`).** A change that can't be done side by side
(how content is signed or addressed) moves accounts instead of converting data in
place. The old version exports each account's archive (`coulomb-archive@1`: plain data
naming no suite, key or layout, sealed with a passphrase), and the new version imports
it into a new account, remaking everything at its original time. Old ids map to new:
the account's own, and other accounts' that already moved (a server keeps the map,
`_moved.cbor`). What points at someone who hasn't moved yet (a reply, a like, a follow,
a circle member) waits in the box and is linked when they arrive (`relink`). Exporter
and importer each know their own version and the archive format, never each other, so
no upgrade code lives in the everyday codebase.
- **Backup and restore.** `coulomb-serve backup FILE` / `restore FILE` (`coulomb/backup.py`)
  copy a stopped server's key, store and accounts' folders as they are, sealed things
  sealed, sessions left out. The store carries its data format (`coulomb-data@1`): a
  server refuses a store it can't read, and so does restore. A running server holds
  `<key>.lock`.
- **Accounts upgrade at sign-in.** Each account folder carries its own format
  (`coulomb-account@1`). A newer version restores an older one's backup whole; an
  account it can't read moves when its owner signs in: the folder is opened with their
  password, here or by the old version's `coulomb-app open-account` (`--archive-opener`),
  put aside, and a new account takes the name and imports it. The server can't do this
  for them while they're away: their keys open only with their password.
- **Moving between servers.** Settings → Move downloads the account's folder as it is
  (a keyless archive) and stops it on that server. On the new server, "Moving here?"
  takes the file and the old password (derived in the browser: `kdf.js` mode `open`).
  The same format is adopted: the same identity and password, the new site its home and
  primary address, the old site still published to (best effort), so followers there
  learn where it went. An older format is opened and imported as a new account.
  `coulomb-serve export-archives` makes the same files for every account at once.
- **What the old site has stays there** (`coulomb_app/web_move.py`). The move file
  leaves out what the account doesn't keep (`Store.leave_at_home`: images, packs,
  pages), naming the old site (`homes`) instead, so it stays small. The new server
  publishes only the files the folder holds to its new home. A background copier
  (`MOVING_IN`) brings the rest across, and until a file arrives, reads fall back to
  the old site (`home_reader`). Objects and packs are checked against their hashes;
  pages can't be checked and are trusted, as the whole file is. What can't be copied is
  retried hourly, and Settings → Archive shows the progress.
- **Shallow or deep.** Settings → Move offers both. A shallow move downloads the account's
  file, and the new server copies the site's files from the old site. A deep move also
  makes the site's files in parts of at most 24 MB (`archive.PART_MAX`, under the upload
  limit), so nothing is needed from the old server. Signing in to a moved account offers
  the file again, and its site's parts (made then, if they weren't). An account file over
  24 MB comes in parts too. Each part names the move (`id`) and its place ("k of n"), so
  parts can be uploaded in any order, one request at a time. "Moving here?" takes every
  part of a deep move before the password step: site parts are kept and put in place
  once the account is adopted. Parts can also be added later in Settings → Archive. A file
  bigger than a part is split across parts and reassembled before it's checked, and a
  missing part only leaves its own files missing. "Stop: leave them out" ends the wait.
  The site's parts are made in the background, and the moved account's page says how
  many are done so far and has a "Check again" button. A lock file tells whether a
  server process is still making them, so a crash doesn't leave the page stuck.
- **Exports in parts.** A passphrase export (Settings → Export) over 24 MB is kept for an
  hour as parts to download (kind `export`). Import takes them one or more at a time, in
  any order, and imports once all have come. After a wrong passphrase they're kept, and
  importing again with no file tries again.
- **Renaming.** A site keeps its files under the name it was made with; every later name
  is an alias (`coulomb/host.py`), and every name it had still serves it and stays
  reserved for it. The identity's primary address becomes the new one: the same
  identity, followers and links. Old names still sign in.

| Role | Primitive | Reference and test vectors |
|---|---|---|
| KEM | X-Wing: X25519 + ML-KEM-768 hybrid | draft-connolly-cfrg-xwing-kem (version pinned in code), FIPS 203 |
| Public-key encryption | HPKE base mode: KEM = X-Wing, KDF = HKDF-SHA256, AEAD = ChaCha20-Poly1305 | RFC 9180 |
| AEAD | ChaCha20-Poly1305 | RFC 8439 |
| Diffie–Hellman (ratchets, tags) | X25519 | RFC 7748 |
| KDF | HKDF-SHA256 | RFC 5869 |
| Signatures | Ed25519, or Ed25519 + ML-DSA-65 hybrid (§II.1) | RFC 8032, FIPS 204 |

- **Where the code comes from.** Use a native implementation where one is present:
  `cryptography`, and its Pyodide build, for X25519, ChaCha20-Poly1305 and, where
  available, ML-KEM. Otherwise use pure Python (`coulomb/x25519.py`, `chacha.py`,
  `mlkem.py`, `hpke.py`), each checked against the official vectors above.
- **The pure-Python caveat.** It isn't constant-time. The app reports which
  implementation is in use (like the "secure store" warning) and prefers native code
  whenever it exists.
- **Domain separation.** Every HKDF `info` and AEAD associated-data string starts with
  `coulomb-<purpose>/v1`.
- **The local vault is separate.** `coulomb.vault` (CV1) is used only for data at rest on a
  device and never appears on the wire. It is not part of this suite.

### C.B.2 Keys

**Status (C.B.2–C.B.5): the box is implemented in `coulomb/box.py`, with hooks in `Repo`.**
- **Working:**
  - box keys in the authority;
  - a keyring per device, delivered on grant;
  - rotation on `revoke_device`, `recover` and `take_over`;
  - sealed records, `Repo.box` (`put`, `edit`, `items`, `delete`);
  - shallow devices sync the box and keyrings whole.
- **Differences from the text below, for now:**
  - **Binding:** a sealed record binds the record's nonce (part of its entity id) instead of
    the entity id itself. The id is the record's hash, so it can't be bound to itself.
  - **Key number:** the HPKE part carries the key number `n`.
  - **Delivery keys:** keyring records carry the target device's `dbox`, which stands in for
    `coulomb.devkeys@1` until messages need it.
  - **Indexing:** sealed records are indexed under their type only. Indexing by tag comes
    with messages, when there is more than one tag.
  - **The public/private boundary** holds by construction: decrypted records never enter the
    store or any index. A test checks that a box write changes no page and that nothing
    published contains the plaintext. Private engine rules come with private follows (step 4).
- **The box backup key** is implemented (`Repo.set_box_backup`, `restore_box`; the app's Devices
  view). Differences from the text below:
  - **Where its public part lives:** a box item (`coulomb.box-backup@1`), not the authority. A
    rotating device reads it there; a device that took over can't, until it restores.
  - **The record:** a keyring record with `"wid"` all zeros, replaced at each rotation, so
    there is one.
  - **Restoring** adds the old box keys to the taken-over device's keyring, seals the whole
    keyring (with the key the take-over made) to the backup key again, and merges the
    message history backed up in the box.
  - **It isn't offered during setup** yet; it's made from Devices at any time. Making a new one
    retires the old one: its record is deleted (what it sealed was already published).


**The identity box key** (one per identity, rotated). The authority gains:

```python
"box": {"n": uint, "suite": 1,
        "pub": bstr,          # X-Wing public key (1216 bytes)
        "tag": X25519PublicKey}   # for pair tags only (C.B.4)
```

Its private parts are the 32-byte X-Wing seed and the X25519 tag key. They are held only by
the identity's devices, in the **keyring**.

**Device keys** (one set per device). None of these go in the authority, which stays small:
- The **device request** gains `dbox`: an X-Wing public key used only to deliver the keyring.
- After being granted, the device publishes one `coulomb.devkeys@1` record, editing it to
  rotate:

  ```python
  {"type": "coulomb.devkeys@1", "wid": WriterId,
   "dbox": bstr,                                       # X-Wing public key
   "ik":  X25519PublicKey,                             # the device's session identity key
   "spk": {"id": uint, "pub": X25519PublicKey, "at": uint},   # signed prekey
   "pqspk": {"id": uint, "pub": bstr, "at": uint},          # ML-KEM-768 signed prekey
   "sig": Signature}                                   # by the WriterGrant's `device` key, domain "devkeys"
  ```

- **Validity.** A reader accepts a devkeys record only if its `wid` is an active writer
  whose grant names the signing `device` key. Revoking the device makes its record void.
- **Prekey rotation.** Signed prekeys rotate every 7 days. A device keeps the two previous
  private prekeys, so messages in flight still open, and deletes anything older.

**Keyring.**
- **What it holds:** a `coulomb.keyring@1` record carries every box private part the
  identity has had (`n = 1…current`), sealed by HPKE (C.B.3) to one device's `dbox`.
- **Who writes it:** the granting admin writes one for each new device.
- **Rotation:** `revoke_device` and `take_over` create box key `n + 1` in the same authority
  revision, and the rotating device writes a new keyring record for every remaining device.
- **What a revoked device keeps:** the keys up to `n`. It can read what it could already
  read, but nothing sealed later.
- **Concurrent rotations** by two admins are an ordinary authority conflict (§3).

**Box backup key** (optional, offered during setup and rotation). A separate X-Wing key
printed alongside the C.P recovery shares. A keyring record is also sealed to it.
- **Opt out:** losing every device then means losing the box. The identity, its public
  content and its follows (once re-added) all survive.
- **Kept apart from recovery:** a leaked backup key exposes box data, never control of the
  identity, and the recovery shares decrypt nothing.

### C.B.3 The sealed record

```python
SealedRecord = {
    "type": "coulomb.sealed@1",
    "suite": 1,
    "tag": bstr .size 16,                  # who can find it (C.B.4); never an identity id
    "seal": {"hpke": {"enc": bstr, "ct": bstr}}          # box and keyring: one recipient key
          / {"ratchet": [Slot, ...]},                    # messages: 2, 4, 8, 16 or 32 slots
    "body": bstr,                          # ChaCha20-Poly1305 under K
}

K    = 32 random bytes, fresh for every version of the record (so the nonce is all zeros)
aad  = "coulomb-sealed/v1" || suite || owner_iid || entity_id || tag
body = AEAD(K, nonce = 0^12, pad(cbor(inner)), aad)
hpke: enc, ct = HPKE.SealBase(pkR, info = "coulomb-box/v1" || owner_iid || entity_id, aad = "", pt = K)
```

- **The inner record** is an ordinary record such as `{"type": "coulomb.follow@1", ...}`.
- **Binding.** The associated data ties the record to its owner, entity and tag, so a record
  copied into another repository, onto another entity, or under another tag fails to open.
- **Who wrote it.** The author is the repository's owner, authenticated by the commit
  signature (static tier) or by the session (C.B.9 inbox).
- **Padding.** The body is padded to 256·2^j bytes. Ratchet slots are padded with random
  dummies, which look the same as real slots.
- **Limits.**
  - Inner records are at most 256 KiB.
  - A message reaches at most 16 devices per identity and 32 slots in total.
  - Images are **sealed blobs** (implemented: `box.seal_blob`, `Repo.put_sealed_blob`): the
    same AEAD under their own K, which is carried in the inner record (`embeds: [{"id", "key",
    "mime", "alt"}]`). Before sealing they pass through `media.clean`; the plaintext is padded
    to coarse steps (at most ~1/16 more) so a blob's size says little.
- **Editing and deleting.** An edit seals a new version under a new K. A delete is an
  ordinary tombstone that erases the ciphertext.

### C.B.4 Finding sealed records: pair tags

A reader fetches only the sealed records meant for it. Each record carries a **pair tag**
that only the two parties can compute:

```text
pair(A, B, nA, nB, epoch) = HKDF-SHA256(X25519(A.tag_priv_nA, B.tag_pub_nB),
                                        info = "coulomb-tag/v1" || nA || nB || epoch)[:16]
```

- **Indexing.** Sealed records are listed in the `time` index under
  `ckey("coulomb.sealed@1", tag)`, so a selection on one tag fetches exactly those records,
  with the usual proof of completeness. Tags never enter `links`, and the core refuses a
  sealed record that has `links`.
- **The personal box** uses `pair(A, A, n, n, epoch = 0)`. Box tags don't change over time:
  box records are in your own repository anyway, so linking them to each other reveals
  nothing new.
- **Message tags change every 7 days.** `epoch = floor(created / 7 days)`. Readers select the
  tags of recent epochs, and after a long absence one selection per missed epoch. A tag
  links messages within one week only.
- **Tags are classical.** They use X25519 alone, because they protect metadata, not
  content. A future quantum attacker could link tags to identities, but couldn't read
  anything. This is stated, not hidden.

### C.B.5 Storage and the public/private boundary

- **Ordinary entities.** Sealed records are entities like any other: in `archive` and in
  `time` (outer type and tag only), synced and published normally.
- **Decrypted data stays on the device.** Decrypted inner records go only into a
  device-local private index. For the box it can be rebuilt from the files plus the keyring,
  like `index.sqlite`. It is never written to `files/` or published.
- **Public and private rules.**
  - **Public rules** are everything a publish round writes: pages, Atom, checkpoints.
  - **Private rules** are the views only you see: Home, notifications, settings, messages.
  - Private inputs can be read only from private rules. Every read is recorded, so a public
    rule that reads private input fails instead of leaking.
  - A property test checks that changing only sealed data changes no published file except
    the sealed record itself.
- **Two kinds of device-local secret state** can't be rebuilt from published files, by
  design:
  - **ratchet session state:** deleting old keys is what forward secrecy means;
  - **message history received through an inbox** (C.B.9).

  Both are sealed in the device vault. Everywhere else, files remain the truth.

### C.B.6 The personal box in the microblog

**Status: implemented.**
- **What's in it:** private follows (the default), the "Publish who I follow" setting, mutes
  all in `microblog/app.py`. The app adds a switch under People, and mute and unfollow
  buttons. (Bookmarks were dropped: a post's own page can be bookmarked in the browser.)
- **Private subscriptions in the core:**
  - `sync.follow(..., private=True)` marks a subscription private: its evidence
    (`coulomb/src/<iid>/`) is never published.
  - The `full` view, which mirrors every import and so would name private subscriptions, is
    published only while every subscription is public. Building `full` from public sources
    only is a later refinement.
- **Links to followed sites** come from each account's own verified canonical location (app
  config), not from the follow record, so a private follow keeps those links.
- **Mutes** filter Home and notifications, which are private views and never published.
- **Drafts** (`microblog.draft@1`: text, and the post it replies to or quotes) are box items: the
  composer's "Save draft", listed under it on Home; posting one deletes it. Images aren't kept.
- **Known limits:**
  - Turning "Publish who I follow" off deletes the public records and moves them into the box,
    but evidence already published under `src/` isn't removed.
  - Public interactions (Bob's public reply to you, shown on your site) are visible as before.


- **Follows are private by default.** A follow is a sealed `coulomb.follow@1` in the box. One
  record per follow keeps concurrent edits on two devices from conflicting. Devices
  subscribe to match the box's follows, as `App.sync` now does with public records.
- **Optional public follows.** "Publish who I follow" is a per-identity setting. It also
  writes the public `coulomb.follow@1` records and enables "X followed you" notifications,
  which exist only for people who publish their follows.
- **Also in the box,** one record per item: mutes, blocks, read markers, drafts,
  and C.P.5 re-trust decisions.
- **Never in the box:** destination credentials stay in each device's vault, entered on each
  device.
- **Syncing.** Shallow devices sync the whole box: one selection on the self tag, with no
  time window.

### C.B.7 Direct messages: the static tier

**Status: implemented** (`coulomb/ratchet.py`, `coulomb/dm.py`; tests in `tests/test_dm.py`).
- **Device keys.** `coulomb.devkeys@1` per device (`ik`, `spk`, `pqspk`, `dbox`, `at`), signed by
  its device key and checked against the grant that names it. Signed prekeys rotate every 7 days;
  the device keeps the two before. Box key rotation now delivers keyrings to each device's
  latest `dbox` from its device keys (the keyring records' copy is the fallback).
- **The ratchet** is pure functions over a cbor-able state; a failed decrypt changes nothing.
  KDF choices are listed in the module. The device's messaging state (identity and prekeys,
  sessions) is device-local: `dm.sealed` under the device vault (`dm.cbor` without one),
  never in the store.
- **History** is kept beside it in `dm.sqlite` (`dmlog`), one row per item, each sealed by the
  vault. What queries need sits next to each row as keyed hashes under a key from the sealed state:
  the conversation, the id and ref, a control's target, and the sender. Times and two flags are in
  the clear. Everything is read and written a page or an item at a time: a conversation newest
  first by `(at, id)` cursors, the chat list from a per-conversation latest time, unread counts by
  query, backup in batches of what's not yet backed up. Nothing about messaging costs in proportion
  to how much was ever said. Older state, with the history in the sealed blob, moves out on
  first read.
- **Search is each device's own.** Messages are sealed end to end, so no service can index them;
  every device indexes what it holds, as background index rules of chat's sealed engine in the
  items file (C.X): `chat.words` (messages), `circle.words` (circle records), `room.words` (the
  rooms' messages), each keyed by a word's first 2 to 10 characters, folded for case and accents
  (CJK as pairs of characters), blinded by the book. The index only proposes; each candidate is
  checked against what it is now (edits, deletions, moderation, a circle left), so collisions and
  stale words never show. What the file gives away is how often hashed words occur together.
  What was held before is added a batch per sync. One query reads the rarest term of each map and
  merges them by (time, key). The web pages search whichever device holds the messages: the
  server's, or the browser device's (C.L.7).
- **What a device indexes is its own choice** (`chat.search` policy, kept in the items file): messages,
  circle posts, rooms; how far back (`days`); how much room (`max_mb`: 200 by default, 50 for the
  browser device, whose state is uploaded). Over the limit, the oldest leave first and a floor
  keeps older ones out until the limit moves. Other schemes (per-conversation choices, an index
  shared between a person's devices through the box) can sit behind the same policy later.
- **Searching on another of my devices.** A device can also ask one of the identity's devices
  trusted with the box (a laptop, a home server, a fully trusted hosted device) to search for it:
  the search goes sealed to that device's delivery key through the identity's inbox service
  (`relay`/`collect`: notes between two of the identity's devices, two minutes at most, waking the
  recipient), and the answer comes back sealed the same way. Only devices trusted with the box are
  answered, and only if the answering device chose to. The service learns that two devices passed
  notes, and their sizes. The asker waits a few seconds, then shows its own results alone.
- **Where a search index can live, by trust** (each a per-device choice, like the rest):
  1. only on this device (built);
  2. on another of my devices (built, above): nothing new learnt by anyone;
  3. on a search service, as keyed hashes (not built): it can't read words, but it sees which
     hidden words match which records on every search, and how often each occurs. Published
     attacks on such searchable encryption (Islam, Kuzu and Kantarcioglu; Cash et al.) recover a
     large share of searches from that, more so with the prefixes the local index keeps. If
     offered, it would keep whole words only, pad entries per record and result lists to fixed
     sizes, key the index per month (so new entries can't be matched to earlier searches), and
     point at the sealed message backups with previews sealed under the box, so a thin device can
     open what it finds. Users would be told plainly what it learns;
  4. on the server in the clear (not built): only where the server is already trusted fully, as
     it can read the messages anyway.
- **Chats show pages.** A chat opens on its newest 50 messages. On the web, scrolling to the top
  loads the page before (`?before=<at>.<id>`, as a fragment). A live refresh asks for everything
  from the oldest message shown (`X-From`), so what was scrolled back to stays. The apps have an
  "Earlier messages" button. Without the script, the links work as plain page navigation. Circle
  chats and public rooms read the same way, newest first from the store's indexes: a reaction is
  newer than its target, so a page's reactions are among the records read down to it.
- **Message records.** `coulomb.sealed@1` with `"from": wid` and `"seal": {"ratchet": [slots]}`;
  a slot is `{"h": encrypted header, "k": ratchet ciphertext of K, "i"?: init}`. Differences
  from the plan above:
  - **The init is encrypted** under a key from the pair's X25519 secret and the record's tag.
    In clear, the prekey ids it names would point at the recipient device's published
    `devkeys`, i.e. say who the message is for.
  - **Tags** are the pair tag of the week (pair secret from both box tag keys, box key numbers
    ordered by identity id). `time` indexes sealed records as `(type, tag, created, entity)`,
    so a reader selects one pair; the box now reads its own items by its self tag per box key.
    Readers look back to their last sync (at least 4 weeks, at most 26) and at the next week,
    so a device that was away reads what it missed. After more than a week away the app says
    once that some messages from then may be missing (a relay keeps a week, an inbox 30 days).
  - **Box key rotation** changes the pair's tags. Senders switch to the new tag; readers keep
    looking under the old pairs' tags for the window, so unread messages aren't missed. The
    authority's `box` lists the previous tag key (`"prev": [n, tag]`), and each device
    remembers the other side's tag keys it has seen until a window after they were replaced
    (for a side that rotated twice between syncs). Nothing is republished. A revoked device
    can still spot messages under an old tag for the window, but can't open them.
- **Groups** use pairwise slots (one per member device, ≤ 32) under a tag from the group secret;
  no sender keys yet. The group state (`coulomb.dm-group@1`: id, members, secret, version) goes to
  each member over the pairwise sessions. Any current member may change it (a stranger may
  not); removing a member gives everyone else a new secret.
- **Nothing is dropped silently.** A message newer than our device keys that we can't open
  stays in the history as a placeholder ("a message from Bob couldn't be opened yet",
  `coulomb.dm-unopened@1`, never backed up or transferred). It's tried again at every read
  and asked for again; opening it by any path (resent, a backup, a transfer) replaces the
  placeholder, and giving up on it (Dismiss) stops the tries.
- **Session reset:** such a message starts a new session to its sender's device with a
  `coulomb.dm-reset@1`, at most once a day per device, delivered like a message (by inbox
  when there is one). The reset names the messages from that device we couldn't open
  (`"want"`: ids, at most 100). The device that sent them seals them again over the new
  session, marked `"resent": {"id", "at"}` and with the original nonce, so the ref is the
  same and edits, reactions and deletions still find it. The receiver keeps a resent message
  only if the id is the sender's own (an entity of theirs, or the inbox id the nonce gives).
  A group message we can't open gets the same reset, over the pair with its sender; a
  `coulomb.dm-resend@1` asks again without a new session. The conversation shows the reset.
- **Encryption health** per conversation: ok, catching up, waiting (messages not opened yet),
  or stuck (an MLS group this device can't follow, C.B.9). The app shows anything but ok under
  the conversation's title, with "Ask again", which does the reset or re-add request now.
- **History on new devices:** the transfer at grant time (`coulomb.dm-transfer@1`, sealed to the
  new device's `dbox`; it deletes the record and rotates its `dbox`) and the box backup
  (`coulomb.dm-history@1` items) are both implemented. "Bob added a device" notices come from
  the authority's writer grants.
- **Microblog and app:** a Messages tab and conversation view; you can message people you follow,
  and the people who follow you can message you. Windowed follows subscribe to the pair's tags
  and the device keys.
- **Tests:** property tests (out of order, skipped keys across chains, healing, tampering,
  foreign slots, the skip limit). Signal publishes no vectors for these KDF choices, and no
  cross-check against a reference implementation was done: part of step 7.


This follows Signal's published designs: PQXDH to start a session, the Double Ratchet with
header encryption, and Sesame for several devices. Each device pair adapts them to
published records.

**Starting a session (PQXDH, prekeys from `devkeys`).**
- **The exchange.** For a recipient device R, the sender device S verifies R's `devkeys`
  against R's authority. It then computes

  ```text
  DH1 = X25519(S.ik, R.spk)   DH2 = X25519(EK, R.ik)   DH3 = X25519(EK, R.spk)
  (ct, SS) = ML-KEM-768.Encaps(R.pqspk)
  SK = HKDF(0xFF*32 || DH1 || DH2 || DH3 || SS, info = "coulomb-pqxdh/v1" || S.wid || R.wid)
  ```

  where EK is a fresh ephemeral X25519 key. The first slot to R carries `{"init": {"wid":
  S.wid, "ek", "spk": id, "pqspk": id, "ct"}}`. Both devices then start the Double Ratchet
  from SK.
- **No one-time prekeys.** A static host can't hand a key out exactly once, so the static
  tier has none (they come from a live service, C.B.9). The resulting gaps:
  - **Forward secrecy for the first message** is limited to the signed prekey's lifetime
    (7 days, plus the two kept for messages in flight).
  - **Replaying the first message** is stopped by the binding of sealed records (owner +
    entity id). A copied init opens nowhere else, and a repeated entity is the same message.

**Ratcheting.** The Double Ratchet with header encryption, as in Signal's specification.
- **Message keys.** A message key encrypts only K, which is 32 bytes. Each slot is
  `{"h": encrypted header, "k": AEAD(mk, K)}`.
- **Skipped messages.** At most 1000 skipped message keys per chain. Skipped keys are deleted
  after 30 days.
- **Finding its slot.** A recipient tries each slot with the header keys of its sessions
  with the sender's devices. There are at most 32 slots, so this is cheap.

**Several devices (Sesame).** A message has one slot for each active device of every
recipient, and for each of the sender's own other devices. The device lists come from each
identity's latest verified authority.
- **Added devices** are shown in the conversation: "Bob added a device on <date>". The
  authority is signed and published with its revision history, so device additions are
  publicly auditable. That is close to key transparency, with no separate log.
- **Revoked devices** get no slot as soon as the sender learns of the revocation.

**Delivery.** A message is a sealed record in the *sender's* repository, published at the
sender's location. Its tag is the A↔B pair tag of its week.
- **Receiving.** A recipient subscribes to that tag on the sender's repository. The app does
  this for everyone allowed to message you. By default that means people you follow; it is
  a setting.
- **A conversation** is both repositories' tag selections, merged by time.
- **Groups.** A group record gets one slot per member device, and its tag comes from a group
  secret.
  - **Sender keys** were planned and never built: a group message carries one pairwise slot per
    member device. C.G keeps these groups as a circle's pairwise key schedule (C.G.4).
  - **Removing a member:** everyone else gets a new group secret.
  - **Size limit:** 32 members (the slot limit).

**Repairing sessions.** A device that can't open a message, for example after losing its
state, starts a new session to the sender device and sends a control message
`{"type": "coulomb.dm-reset@1", "want": [ids]}`. The sender then uses the new session and
sends the named messages again (see "Nothing is dropped silently" above).

**History on new devices.** Off by default; two opt-in ways:
- **Transfer at grant time.** The granting device seals its message history to the new
  device's `dbox` in a sealed record. The new device deletes that record (a tombstone) once
  it has read it, then rotates its `dbox`.
- **Backup in the box.** Message batches are written as box records, sealed to the box key.
  This is Matrix's key-backup trade-off: history on any device in exchange for forward
  secrecy. The app says so when it's turned on.

**Gaps between our own devices.** Every message is sealed to each device, so each holds the
history from when it joined. Two things leave a device short: a transfer holds only the newest
(`TRANSFER_MAX`), and a device away longer than a relay (7 days) or an inbox (30 days) keeps
messages misses some. Our other devices fill such gaps, with no shared key:
- The device asks in the box (`coulomb.dm-gap-ask@1`, own devices only): the range, its current
  `dbox`, and per answering device where it goes on from. A transfer asks for everything older than
  it; coming back after `AWAY_MS` asks from just before it went.
- Each other device answers once per ask with its history in the range, newest first, in up to
  `GAP_CHUNKS` records (`coulomb.dm-gap-fill@1`, each up to `TRANSFER_MAX`, one `at` never split)
  sealed to the asking device's `dbox`. The last says there is nothing older.
- The asking device reads them (duplicates fall away by id), deletes them, rotates its `dbox`, and
  updates its ask. The range is done once every other device has sent its last fill.
- An ask or fill of a device that's no longer ours is deleted by whichever device sees it.
Only history items go (not placeholders, resets or resend requests); a third device can't open a
fill, and the box shows only the range.

### C.B.8 What the static tier gives, and what it doesn't

**Gives:**
- content confidentiality, with post-quantum key establishment;
- forward secrecy after the first exchange, and for first messages after 7–21 days;
- healing after a compromise (the DH ratchet);
- authenticity, from sessions and commit signatures;
- recipients hidden behind pair tags;
- a publicly auditable device list.

**Doesn't give:**
- **No deniability.** Records sit in signed commits. A recipient who reveals a message's K
  proves who wrote it.
- **Some metadata.** Observers see that sealed records exist, their size buckets, when they
  were written, and how many slots they have. Tags link messages within a week.
- **No messages from strangers.** Someone who doesn't subscribe to your tag never sees your
  message.
- **No post-quantum healing.** Healing after a compromise is classical. That doesn't affect
  archived messages, because the root of every session chain includes the ML-KEM secret.

### C.B.9 Live services

**Status: implemented** (`coulomb/services.py`, `coulomb/mls.py`; tests in
`tests/test_services.py`, `tests/test_mls.py`, `tests/test_mls_groups.py`). The services run
from `coulomb-serve` with chosen roles, on a key-value store, serving many identities (C.L.2).
The authority lists `services`
(≤ 8; kinds inbox, prekeys, sequencer). Differences from the plan below:
- **Retries, as planned** (`Messenger.retry_outbox`, run by each sync; tests in
  `tests/test_retry.py`):
  - **Waiting:** a message whose inbox is out of reach waits ("waiting for their inbox") and is
    tried again at each sync, at most every 30 s.
  - **Live preferred:** after 10 minutes the message is published, marked "their inbox was
    unreachable".
  - **Live required:** the message keeps waiting until the inbox takes it, or the sender drops it
    (`unsend`).
  - **Idempotent tries:** every try keeps the message's nonce, and so its ref; the content key
    is fresh each time. A try that got through although its answer was lost, followed by
    another, is read once.
  - **If they drop their inbox, or the conversation is set to static,** the message is
    published at the next sync.
- **The inbox item** carries the sender's identity envelope and device keys, so a stranger's
  message request opens without following them.
- **The sender's own copy** goes to its own inbox as a device-signed submission (not counted
  as a stranger's).
- **MLS** (`coulomb/mls.py`) is TreeKEM and the key schedule following RFC 9420's structure, with
  this project's primitives (X-Wing HPKE, HKDF-SHA256, ChaCha20-Poly1305, Ed25519). It is not
  wire-compatible with MLS, and has had no review: part of step 7. Simplifications:
  - commits carry their adds and removes by value and always an UpdatePath. The one standalone
    proposal is leaving: a member proposes removing its identity's own leaves, and the next
    commit, by anyone, carries it out. There are no external commits, PSKs or tree truncation;
  - a device's key package is `kp` in its devkeys (an X-Wing key, rotated weekly like the
    signed prekeys). It serves for the Welcome and as the first leaf key, until the device's
    first commit replaces it (done at its first upkeep);
  - each leaf's message chain is derived from the epoch's encryption secret by label, not
    through a secret tree. All chains are derived when the epoch starts, and the secret is
    deleted.
- **Groups.** `Messenger.create_mls_group` adds every device of each member (and our other
  devices); `mls_add`, `mls_remove`, `mls_leave`, `mls_update`; `send_mls` publishes under the
  epoch's exporter tag (weekly). A member keeps the last three epochs' secrets, and while
  catching up across more commits it keeps each epoch it passes through until two read passes
  have read its messages (at most 64). Welcomes go over the pairwise
  sessions (`coulomb.mls-welcome@1`; the history keeps it without its secrets), or through the
  box when only our own devices were added. Pairwise groups (C.B.7) stay for when there is no
  sequencer.
- **Upkeep is automatic,** in `Messenger.sync`, the one call that does all of messaging's
  routine work (device keys, history transfer and backup, prekeys, receiving, groups); a step
  that fails is noted in `problems` and the rest still run. For each group, after reading the
  sequencer:
  - **new devices** of members (verified devkeys with a key package) are added;
  - **revoked devices** (writer ended in their identity's authority) are removed;
  - **leave proposals** are carried out;
  - **a fresh member** replaces its key-package leaf key with one commit.

  Each commit plans its changes after reading the sequencer, so members racing to do the same
  upkeep don't repeat it. Our identity's first device in the group acts at once for our own
  devices, and the group's first device for anything; everyone else waits a day first, in
  case those are offline.
- **A device that can't follow its group re-joins.** Members skip invalid entries alike, so
  one failure means nothing; but a failure at our epoch followed by entries for a later one
  (or relayed messages beyond our epoch at two reads running) means the others applied what
  we couldn't, e.g. after restoring an old state. The device marks the group stuck (it stops
  sending and committing) and asks its members over the pairwise sessions
  (`coulomb.mls-rejoin@1`: the group, the time of the last message it read; every 6 hours at
  most). Members' upkeep removes its leaf and adds it again from its key package (the first
  device at once, others after 10 minutes), the stuck device takes the new Welcome, and each
  member's device sends again, as resent, what it sent since that time. A Welcome that
  couldn't be opened is handled the same way: the reset naming it makes the device that sent
  it add that device again.
- **Reading members you don't follow.** On the static tier a message is in its sender's
  repository, so every member must read every other. The group carries a directory of members'
  locations: an Add names them, the Welcome copies the whole directory. It's a hint, since an
  identity verifies itself when fetched. `Messenger.contacts()` lists the identities to read,
  and the microblog subscribes to those it doesn't follow privately, for their profile, device
  keys and our tags only. The history records who joined and left (`coulomb.mls-members@1`).
- **In the app:** Messages has a Groups section. You can start a group with people you follow,
  add and remove people, leave, and see the group code. Membership notices show in the
  conversation. Today a new group is an MLS group when a sequencer is among your services and a
  circle (C.C) otherwise, so groups never need a live service. Under C.G every group is a circle
  and its creator picks the key schedule.
- **The sequencer** sees a group id, sizes and times, never members or content. Posts are
  signed with the group's posting key, derived from each epoch's exporter secret: a commit names
  the next epoch's key, so removed members can't post. Fetches may be signed with any key the
  group had (a removed member can still see that the group is active). `post` is a compare-and-swap
  on the head, so a commit made from a stale state is refused and its author applies the newer
  ones and tries again. Each entry is signed over `(group, seq, h, chain)`; members check the
  chain and flag a break. Members apply the first valid commit for their epoch and skip
  anything else; the check is the same for everyone, so all skip alike.
- **A sequencer showing members different orders** splits the group into parts that stop
  hearing each other (each part has its own epoch keys and tags). `mls_groups` shows each
  member a group code from the epoch authenticator to compare; comparing automatically isn't
  done.
- **Not yet:** push, witnesses standing in for a lapsed recovery location (C.P.3), and asking
  witnesses on first contact anywhere but the app's follow (it checks when witnesses are set).

An identity lists its services in the authority. Admins edit the list like locations, and
each service signs its responses with its own key:

```python
"services": [{"kind": "prekeys" / "inbox" / "sequencer", "url": text, "key": PublicKey}, ...]   # ≤ 8
```

- **Your own services.** Your inbox and prekey dispenser are yours, like your location; a
  group's sequencer is chosen by its creator. All are small and stateless or bounded, and
  can run on a cheap server or a serverless function.
- **Witnesses are the reader's.** They are configured by the reader, not by the identity
  being checked, because an attacker would list their own.
- **Signed requests.** Device requests to a service are signed by the device's key, with a
  timestamp and a nonce.

| Service | Adds | If it's absent, broken or lying |
|---|---|---|
| **Prekeys** | Hands each one-time prekey out once: full first-message forward secrecy, as in PQXDH with one-time keys | Senders use the signed prekeys (static tier). A key handed out twice fails to open the second time, since the recipient deleted it. The recipient resets that session and flags the service |
| **Inbox** | Delivery without publishing: the ciphertext is deleted after every recipient device fetched it. No public archive, no public tags, and deniable messages (no commit signature). Messages from strangers, and push | Senders fall back to static delivery. The inbox sees arrival times, sizes and network addresses, never who sent a message |
| **Sequencer** | One agreed order of group changes, which makes MLS (RFC 9420) groups possible: efficient, with forward secrecy and healing | New groups are circles (C.C); under C.G, a circle's epoch-key or pairwise key schedule (C.G.4). A sequencer that shows members different orders is detected, because MLS epoch authenticators diverge |
| **Witness** | Signed, timestamped observations of an identity's authority and recovery events, for first contact (§3 replay gap, C.P) | First contact falls back to remembering the highest version seen |

**Prekeys.**
- **Upload:** a device uploads one-time X25519 and ML-KEM-768 prekeys in batches, each signed
  by its device key.
- **Claim:** `claim(wid)` returns one of each and deletes it, with rate limits. When the
  service runs out it says so, and senders fall back to the signed prekeys.
- **Use:** the PQXDH init names the one-time key ids, and SK adds `DH4 = X25519(EK, R.opk)`
  and a second ML-KEM secret.

**Inbox.**
- **The envelope** is `HPKE(box_pub_B, cbor({"from": iid, "wid": wid, "record": SealedRecord}))`.
  The outer layer hides the sender from the inbox ("sealed sender"). The record's ratchet
  slots carry the forward secrecy. The outer layer uses the long-lived box key and protects
  only the sender's identity, not the content.
- **Delivery and deletion.** Every device of B fetches an item and acknowledges it. The inbox
  deletes an item when all of B's active devices have acknowledged it, or after 30 days.
- **Spam control.**
  - **Contacts:** B gives each contact a random delivery token inside a message. Submissions
    with a valid token are accepted, and B can revoke a token at the inbox.
  - **Strangers:** without a token, submissions are rate-limited by the inbox and shown to B
    as message requests.
- **Authenticity** comes from the session: only the sender device can derive its keys. No
  signature is involved, which is what makes these messages deniable.
- **The sender's own copy** goes to the sender's own inbox if it has one; otherwise its slots
  for its own devices are published statically under the A↔B tag. Received messages are
  kept in the device's history (C.B.5).
- **Unsending** asks the inbox to delete an item not yet fetched. After that it's a control
  message that clients honour but can't be forced to.

**Sequencer.**
- **What it orders:** MLS handshake messages (proposals and commits). It assigns each a
  sequence number and signs `(group, seq, hash chain)`.
- **Application messages** go through the sequencer's relay when it has one (C.L.1, layer 3),
  and are published too unless the device turned the archive off; without a relay, they're
  published. Their tag comes from the MLS exporter secret of each epoch.
- **Detecting a lying sequencer:** members include the epoch authenticator in their
  messages, so divergent orders show up.

**Witness.**
- **What it does:** on request it fetches an identity's locations and signs
  `{iid, gen, rev, authority digest, recovery position, at}`.
- **First contact:** a client asks k of its own witnesses and requires them to agree with
  what it fetched.
- **Lapsed locations:** a witness's signed observation that a C.P recovery event was served
  at a location at a given time can stand in for that location after it has lapsed
  (C.P.3).

**Negotiation and downgrades.**
- **Per message:** a sender uses the best tier both sides support, and each message shows
  whether it was published or delivered.
- **When a listed service is unreachable:** the authority says the service exists, so a
  sender knows it's missing. It retries for up to 10 minutes, then falls back to the static
  tier and marks the message.
- **Per-conversation delivery setting:** *live preferred* (the default), *live required*
  (wait instead of falling back), or *static only*.
- **Why downgrades are tolerable:** an attacker who blocks a service forces the static tier,
  which is acceptable only because the static tier is sound on its own.

### C.B.10 What changes, and the order of work

**Changes:**
- **Identity:** the authority gains `box` and `services`, and the device request gains
  `dbox`. Revocation and recovery rotate the box key.
- **Core:**
  - primitives (C.B.1) with vectors;
  - the record types `coulomb.sealed@1`, `coulomb.keyring@1` and `coulomb.devkeys@1`;
  - sealed blobs;
  - indexing by tag (`time` only, never `links`).
- **Engine:** public and private rules; a device-local private index.
- **Recovery:** the optional box backup key, set up with the C.P recovery policy.
- **Microblog:** private follows (with "Publish who I follow"), mutes, drafts and
  messages.

**Order of work.** Each step lands with its tests.
1. **C.P recovery policies.** They change the genesis, so they come first.
2. **Primitives.** `x25519`, `chacha`, `mlkem`, `xwing` and `hpke`, with the RFC 7748,
   RFC 8439, FIPS 203, X-Wing draft and RFC 9180 vectors, behind native implementations
   where present.
3. **The box.**
   - `box` in the authority, keyrings on grant, revoke and take-over, the box backup key;
   - sealed records and pair tags;
   - private rules and the private index, with the "nothing published changes" property
     test.
4. **Private follows,** then mutes and drafts.
5. **Messages, static tier.**
   - `devkeys` and prekey rotation;
   - PQXDH, the Double Ratchet with header encryption, and Sesame fan-out;
   - session reset; history transfer and backup.

   Tests: the Signal specifications' worked examples, and cross-checks against a reference
   implementation used only in tests, never shipped.
6. **Live services:** the inbox first (the biggest gain: no archive, strangers, deniability),
   then prekeys, then witnesses, then the sequencer with MLS.
7. **External review** of steps 2, 3 and 5 before messages are offered to anyone.

**Progress:** steps 1–6 are done, the box backup key (C.B.2) included. Step 7 is for people
outside this project.

---

## C.K — Who holds which secret: kinds, device trust and vault tiers (implemented)

**The line between core and deployment.** The core decides *who may hold* each secret: which
devices get which keys, how keys reach them and when they rotate. These rules are the same on a
phone, a laptop, the command line or a hosted account, and other devices must agree on them. A
deployment decides *where* a device keeps its secrets and *how they're unlocked*: the platform
keystore, a passphrase, a password-derived key opening a blob on a server. Nobody outside the
device sees those choices. Test: if another implementation, or another of your own devices, has
to agree on it, it's core.

### C.K.1 Kinds of secret

| Secret | Held by | Tier on a device (C.K.4) |
|---|---|---|
| Recovery keys | offline (C.P) | none: never on a device |
| Controller | one device, or a passkey later (C.L.6) | controller |
| Writer, publisher (device key), admin cert | each device its own | everyday |
| Own box keyring (C.L.7: follows, mutes, drafts, settings) | every device of the identity | everyday |
| Box keyring (what others send the identity: circle keys, welcomes, history backups) | only devices trusted with the box (C.K.2) | private |
| `dbox` (receives keyrings) | each device its own | private (its public part: everyday) |
| Messaging state (PQXDH, ratchets, MLS, prekeys) and message history | one device, never copied | private |

### C.K.2 Device trust: the box grant field

A writer grant may carry `"box": false`: the device is not trusted with the box. Absent means
trusted, so every grant from before is a trusted device. The core enforces what follows:
- **Keyrings:** a box keyring is delivered only to trusted devices, on grant and at every
  rotation. The own box's keyring goes to every device.
- **Messaging:** an untrusted device publishes no `devkeys`, and readers ignore any `devkeys` of
  a device whose grant says `"box": false`. Nobody encrypts a DM to it, and it never joins an MLS
  group, a room or a circle (they all reach devices through `devkeys`).
- **Changing trust** (`Repo.set_device_box(wid, trusted)`) is an authority change. Dropping a
  device's trust makes the box key stale (C.K.3), since it may have held it.

Uses: the hosted server's device (C.L.7), a bot or feed tool, a backup service, a CI publisher.

### C.K.3 Box rotation without the box on the admin

An admin that holds the box keyring rotates as before (C.B.2): one authority revision with key
`n + 1`, then a keyring for each remaining trusted device. An admin that doesn't (an untrusted
device, or one whose private tier is locked) can't make a key the others should use, so the work
is split:
- **The admin** revokes the device (or drops its trust) and marks the authority's box entry
  `"stale": true`. The own box it rotates itself, since it holds that.
- **A trusted device** that sees a stale box makes the next key (`n + 1`, `prev` the current tag
  key), keeps its private parts pending in its private tier, and publishes a
  `coulomb.box-proposal@1` record: `{"wid", "box": the new authority entry}`, signed by its
  device key (domain `box-proposal`), like `devkeys`. If it is an admin itself, it rotates
  directly instead.
- **An admin** adopts a proposal when the box is stale and the proposal is valid: signed by an
  active trusted device's key, `n` one past the current, `prev` the current `[n, tag]`. It
  publishes the authority with the proposed entry (not stale) and deletes the proposal. Of
  several, the earliest `(at, wid)` wins.
- **The proposer**, seeing its pending key in the authority, adds it to its keyring and delivers
  the keyring to every trusted device (and to the box backup key). A proposer whose key lost
  drops it.

Until a trusted device has synced, others keep sealing to the stale key, which the removed
device may hold. That window is the cost of an admin that can't read the box.

### C.K.4 Vault tiers within a device

Every device's secrets are sealed in three tiers, each under its own master key
(`coulomb.vault`), so that each is open only while it's needed:

| Tier | Files | Holds | Open |
|---|---|---|---|
| everyday | `keys.sealed` | writer, publisher, admin cert, own keyring, `dbox` public part, label, locations | always: background sync, posting, follows and settings work |
| private | `private/keys.sealed`, `private/dm.sealed`, `private/dm.sqlite`, `private/circles.sealed` | box keyring, `dbox`, a pending box key, messaging state, history, circle state | only while the user is there (`Repo.unlock_private`, `lock_private`) |
| controller | `controller.sealed` | the controller key | per use, through a callback; never kept open |

- **Locked private tier:** sync still fetches every sealed record (they're published files), but
  nothing opens them. The box, DMs, rooms and circles raise `Locked` (a `BoxError` and a
  `RepoError`), and notifications can say only that something arrived. An own keyring delivered
  meanwhile is absorbed at the next unlock.
- **Defaults:** given one vault, all three tiers use it and are always open (the command line,
  tests, servers). The everyday tier never needs the others to be open.
- **Platform masters** (deployment, `coulomb_app.secrets.platform_private_master`; the app's
  `Client` keeps the private tier open while the app is in front and closes it once the app has
  been in the background longer than this device's setting (30 minutes unless changed, from a
  minute to a day); opening Messages opens it again, silently on Android
  within a few minutes of a screen unlock, with Face ID or the passcode on iOS; the Android and
  iOS providers are untested on devices):

  | Platform | Private tier master | Controller tier master |
  |---|---|---|
  | Android | a Keystore key that needs user authentication: it opens within five minutes of a screen unlock (or after the credential prompt), and stays open in memory while the app is in use | the everyday master, until a prompt per use |
  | iOS | a Keychain item that needs user presence | as Android |
  | Desktop | the everyday master (the OS keyring); a separate password for messages is not built yet | the everyday master |
  | Desktop without a keyring | a password; never a key file beside the data (`FileMaster` only for tests and headless servers) | the same password |
  | Hosted web | the browser device's sealed blob (C.L.7) | the server's device, until a passkey (C.L.6) |

- **Backups:** the `private/` directory is kept out of platform backups: macOS (Time Machine)
  and iOS by the backup-exclusion attribute; on Android a restored copy can't be opened, since
  Keystore keys are never backed up. A copy of ratchet or MLS state restored elsewhere would
  fork it. A device restored without its private tier reports `Repo.private_missing`; Chat offers
  to set it up again (`restart_private`: a new delivery key, device keys published anew, the box
  keyring delivered again by another trusted device; alone, a box backup key or `start_new_box`). Linux and Windows have no standard exclusion.

---

## C.L — Live infrastructure: layers, roles and deployment (partly implemented)

**Status:** C.L.0, C.L.2, the push service (layer 1), the sequencer relay and the content host
(layer 3) are implemented; the query layer (layer 4) is designed in C.A. Replaces §10's Stage 1 and Stage 2 note. The live services
of C.B.9 are one layer of it.

**The rule is C.B's, for every layer.** Static hosting alone is a complete deployment. Every
layer is optional. A live piece can make things faster or add a guarantee, but if it's absent,
broken or malicious, things are only slower or unavailable, never less safe.

**Why latency needs more than C.B.9.** It has three causes:
- **Publishing is slow.** A git push or Pages deploy takes up to a minute. The inbox avoids it for
  one-to-one messages; group messages and public posts still wait.
- **Nobody tells the reader.** `hints.py` pushes to an HTTP server the reader runs, which a phone or
  browser can't. The app never syncs by itself.
- **Fan-in.** A reader fetches each source, and each group member reads every other member.

### C.L.0 Static hosting alone is a complete deployment

**Requirement.** Nobody has to run or borrow any live service. Everything that static files
*can* carry works with them alone, and a live piece only adds speed or a guarantee on top. This
is what an identity with only a static host (and no services listed) has:

| Feature | Static hosting alone | What a live piece adds |
|---|---|---|
| Posts, replies, reactions, edits, deletes, follows, profiles, the site | everything | a content host: seconds instead of a deploy's minute |
| Private follows, mutes, drafts (the box) | everything | — |
| One-to-one messages | everything (C.B.7), PQ forward secrecy after the first exchange | inbox: unpublished, deniable; prekeys: first-message forward secrecy |
| Groups | static-tier groups (C.B.7): add, remove, leave, a directory of members' locations, membership notices, replies, reactions, edits | sequencer: MLS (one agreed order, so changes made at the same moment don't conflict; cheaper for larger groups) |
| New devices, revocation, recovery | everything | witnesses: first-contact checks |
| Learning that something is new | the app polls the sites it reads: every 20 s while a conversation is open, every 2 min otherwise, backing off to 10 min when they fail (`POLL` in the app) | push: a wake-up instead of polling |

**What can't work on static files, by their nature:**
- **Messages from strangers.** A reader only reads sources it subscribes to, so someone it
  doesn't follow can't reach it. An inbox can.
- **Hearing about replies from people you don't follow.** For the same reason, this needs a
  query service.
- **Instant delivery.** Polling is as fast as the polling interval and the host's publishing.

**Static-tier groups** have one known limit: any member may change the group, and when two
change it at the same moment, the later change wins. A group's state goes to each member over
the pairwise sessions, and a member who is removed is told so. `Messenger.new_group` makes an MLS
group when we list a sequencer, else a static-tier one; `all_groups`, `group_add`,
`group_remove` and `group_leave` handle both kinds, so the app treats them alike. C.G replaces
this choice with a circle's key schedule (C.G.4).

### C.L.1 Layers

| Layer | What it adds | Pieces | State it keeps |
|---|---|---|---|
| **0. Static** | everything, slowly | any static host (git, Pages, S3) | none of its own |
| **1. Wake-ups** | "something is new: sync now", to phones and browsers | push service | **none** |
| **2. Guarantees** (C.B.9) | first-message forward secrecy, unpublished and deniable delivery, MLS ordering, first-contact checks | prekeys, inbox, sequencer; witness | bounded and expiring; witness none |
| **3. Fast transfer** | data before the static host has it | inbox (one-to-one, done); sequencer relay (groups); content host | bounded (relay); everything (host) |
| **4. Query** (C.A) | answers across identities | head relays, query services, caches: replies from strangers, tags, search later | signed heads and pointers; copies only with the author's consent |

**Wake-ups (layer 1).** **Implemented** (`services.Push`, `Messenger.set_push`, `watch`,
`wake_pending`, `wait`; the app's waker; tests in `tests/test_push.py`). As built:
- **Channels:** a mailbox the device long-polls (`wait`, up to 30 s), a webhook (an empty
  POST, for servers), and platform push (`coulomb/platform_push.py`, `Push.add`; tests in
  `tests/test_push_crypto.py`), so phones and browsers are woken without holding a connection:
  - **Web Push** (`{"kind": "webpush", "endpoint"}`): an empty POST with a VAPID token (ES256).
    It's always on: the VAPID key is derived from the service's key, and published in
    `/.well-known/coulomb.json` (`push.vapid`) for browsers to subscribe with. No payload, so
    nothing to encrypt.
  - **APNs** (`{"kind": "apns", "token"[, "sandbox"]}`): a background notification over HTTP/2
    with a provider token (ES256), from the operator's .p8 key (`--apns-key`, `--apns-key-id`,
    `--apns-team`, `--apns-topic`). The standard library has no HTTP/2, so a minimal client for
    one request per connection is included.
  - **FCM** (`{"kind": "fcm", "token"}`): a high-priority data message through the HTTP v1 API,
    with an OAuth token from the operator's service account (`--fcm-account`, RS256).
  - The signatures are pure Python (`p256.py`, RFC 6979 nonces; `rsa.py`; `der.py` reads PKCS #8
    keys), checked against RFC 6979's vectors and OpenSSL. A token or subscription the platform
    says is gone is dropped silently: the device registers again when it next runs.
  - **Devices** switch with `Messenger.set_channel` (the app: `Profile.set_push_channel`). The
    new token goes to the inbox and the sequencers (`watch` with `replaces`, dropping the old
    token) and to contacts with the next message. Getting the token from the platform (iOS's
    `registerForRemoteNotifications`, Firebase on Android, a service worker's
    `PushManager.subscribe` in the browser build) is the app's part, not built yet; nor is
    showing a notification, which browsers require for each Web Push message.
- **Merging:** a mailbox flag is set again at no cost, so every wake-up counts (merging could drop
  one that came just after the device took the last). Channels that cost something per delivery
  merge wake-ups closer together than 2 s.
- **Who wakes whom:**
  - **Contacts:** our wake token rides along in our messages (`_wake`, once per conversation,
    again when it changes; stripped before the history keeps them), and in group messages.
    Whoever publishes a message to us wakes us once it's published (`wake_pending`, after a
    successful publish: earlier, we'd sync before it's there).
  - **Our inbox** wakes our devices at each delivery.
  - **A group's sequencer** wakes members at each entry.
  - Registrations (`watch`) last 30 days and are renewed daily by `Messenger.sync`.
  - **Signed-in web accounts** (the hosted front end, `coulomb_app/hosted.py`) run on the same
    server as their push service, so they're woken in-process: the push service tells the front
    end each mailbox it flags (`Push.on_mailbox`), and the content host each site that changes
    (`Host.on_change`), which wakes the accounts that follow it. They sync every 20 s only while
    a page of theirs is open, every 10 minutes otherwise, and at once when woken.
- **The app** long-polls on a thread of its own, syncs at each wake-up, and polls only every
  2 minutes while the push service answers. The browser build keeps polling: a blocking wait
  in its worker would hold up everything else.
- **Groups:** the sequencer wakes members at each relayed message too, so in an MLS group even a
  member who never sent anything (and so never gave out its token) is woken. Without a relay,
  such a member polls.

The design, as planned:
- **A wake-up carries no authority** (as hints today): it only decides *when* a device runs an
  ordinary verified sync. A forged one costs a sync.
- **Readers register; publishers don't push.** Follows are private (C.B.6), so a publisher can't
  know whom to tell.
- **The push service is stateless.**
  - `register(channel)` returns a **wake token**: the device's channel (a Web Push subscription,
    an APNs or FCM token, or a long-poll mailbox) sealed under the service's own key.
  - `wake(token)` opens the token and forwards an empty notification.
  - It needs no database, so it can be a serverless function. Long-poll mode holds open
    connections in memory, but stores nothing.
- **Who gets tokens.**
  - A device gives its wake token to its own inbox and to the sequencers of its groups. They call
    `wake` after a delivery or a post.
  - Contacts get the token privately, inside a message (as inbox tokens are now).
  - Public posts are found by polling, or through a hub from layer 4.
- **Any push service works.** It's the reader's choice, like a witness. The service learns that a
  device gets woken, and when; nothing else.
- **The app** runs a sync loop: a wake-up triggers a sync; while the app is open it also polls
  slowly. `hints.py` stays for builders and mirrors.

**Fast transfer (layer 3).**
- **The sequencer relay.** **Implemented** (`Sequencer.relay`/`relayed`, `Messenger._relay`,
  `_receive_relay`; tests in `tests/test_relay.py`).
  - **Posting:** a group application message is posted to the group's sequencer, signed with the
    current posting key, so only members of the current epoch can post.
  - **Reading:** members read with any key the group had, from a cursor, right after the
    handshakes; one fetch per group replaces one per member's site.
  - **Retention and order:** the sequencer keeps each message for 7 days, in arrival order. No
    agreed order is needed for them, since each sender's chain orders its own, so a post is never
    refused for being behind.
  - **Waking:** a relayed message wakes the members who registered (layer 1).
  - **What the sequencer sees:** ciphertext, sizes and times; never members, senders or content.
  - **The record's AEAD is bound to the group, not the sender.** That way the same record can be
    relayed, where the sequencer mustn't learn who sent it, and published. The sender comes from
    the MLS leaf, whose key signs the message. For a published copy, the leaf's identity must be
    the identity that published it. Older records, bound to the sender, still open.
  - **Publishing:** by default a relayed message is published too (`set_group_archive`). That
    gives an archive past the 7 days and a copy for any member whose reading of the relay fails.
    Readers skip the published copy of what the relay already brought, by its reference. With the
    archive off, relayed messages are never published, like an inbox.
  - **A message from an epoch the reader hasn't applied yet** (a commit posted after its last
    read) stops the reading there; it resumes after the next read of the handshakes, so nothing
    is skipped.
  - **No relay** (an older sequencer, or one out of reach): the message is published, as before.
- **The content host.**
  - A publication target (`put`, `delete`, `get`) behind signed device requests. Writes land in a
    store (filesystem, SQLite, Postgres, object storage) and are served at once at the identity's
    location.
  - Every file verifies itself, so the host is trusted for availability only.
  - A git or Pages copy can stay on as a mirror.
  - It needs no change to the authority: it's a location, plus a destination the devices are
    configured with.
  - **Implemented** (`coulomb/host.py`: `Host`, `HostTarget`; the app's "host" destination and
    `create_from_invite`; tests in `tests/test_host.py`). As built:
    - **Sites:** `POST /host/` takes device-signed `apply` batches (puts and deletes, about 4 MB per
      request) and `put_if`, the compare-and-swap for view heads. `GET /s/<name>/` serves the files
      with each path class's caching headers, at once.
    - **Storage:** files live in the server's key-value store, one namespace per site. A per-site
      quota applies (1 GB by default); usage is counted approximately.
    - **Accounts by invite:**
      - The operator makes a one-time invite (`coulomb-serve invite NAME`, or `--invite NAME` at
        start); `--open-signup` takes anyone.
      - The invite is one line holding the host, its key, the code, the name, and the server's
        other roles.
      - A device claims the name with it; claiming binds the name to the identity and to that
        device's key.
    - **Who may write:**
      - Once the site holds `coulomb/identity.cbor`, its authority decides which devices may write,
        as for every service.
      - A new identity file must verify and be no older than the last one. Its signer must be an
        active device of the current authority or of the new one; the second case is a recovery,
        whose events must verify.
      - The identity file can't be deleted, and paths can't escape the site.
    - **Setting up from an invite (the app):** pasting an invite at setup creates the identity at
      `…/s/<name>/`, claims the site and makes the host its home destination. It also lists the
      server's inbox, prekeys and sequencer in the identity and uses its push service. That's one
      step for a friend joining a test server.
    - **Gaps:**
      - Adding a second device to a hosted identity has no invite path in the app yet; the
        destination can be added by hand under Publish.
      - A recovery event whose location factor is this host is counted as served by the host
        itself, so the factor adds nothing for a hosted location.
      - Postgres hasn't been tried.

### C.L.2 Deploying a subset

**Status: implemented** (`coulomb/kv.py`, `coulomb/serve.py`; tests in `tests/test_serve.py`).
Every live piece has the same shape: `handle(request bytes) -> answer bytes`, signed by the
service's own key. On top of that:
- **State behind a small interface** (`coulomb.kv`):
  - The operations are get, put, add (insert if absent), delete (says whether it removed
    something), scan by prefix, and count, with expiry.
  - The backends are memory, SQLite and Postgres. Postgres needs `psycopg`, and its SQL is the
    subset both speak; it hasn't been run against a real server yet. Serverless key-value stores
    come later.
  - Services keep their state in small keys, so several processes can share one store. A race
    is settled by `add` or `delete`:
    - a sequencer claims its next entry with `add`, so two racing posts can't both win;
    - a one-time prekey goes to whoever deletes it;
    - a request nonce is claimed with `add`, so replay protection holds across processes.
- **Many tenants.**
  - One inbox or prekey service serves any number of identities. Unsigned requests name theirs
    (`to` for an inbox submission, `iid` for a prekey claim).
  - An identity is a tenant either because the operator listed it (`--tenant ID=URL`) or, on an
    `--open` server, because one of its devices enrolled it. Enrollment checks that the
    identity's authority lists the service, by kind and key.
  - Devices enroll by themselves on first use (`Messenger._own`), with no operator step.
  - The highest authority version seen is stored, so a rollback is refused across restarts.
- **One program, chosen roles:** `coulomb-serve` (also `python -m coulomb.serve`). Each role
  answers at its own path (`/inbox/`, `/prekeys/`, `/sequencer/`, `/witness/`), and all of them
  sign with the server's one key. `wsgi_app(roles)` serves the same roles from any WSGI host.

  ```
  coulomb-serve --roles witness                                                # keeps nothing
  coulomb-serve --roles inbox,prekeys,sequencer --store sqlite:///s.db --open  # one small server
  coulomb-serve --roles all --store postgres://… --open                        # several processes
  ```

  The push service, the relay (part of the sequencer) and the content host (`--roles host`) are
  in the same program.

  **Deploying in pieces**, so each runs where it's cheapest:
  - **Sites in object storage** (`--sites-s3 https://ENDPOINT/BUCKET[/PREFIX]` with
    `--sites-url`; keys in `COULOMB_S3_KEY`, `COULOMB_S3_SECRET`): S3, R2, B2 or MinIO, read by
    everyone from the bucket's address or a CDN's in front of it. Heads and identity files stay
    in the store too, which remains the authority (compare-and-swap); everything else is only in
    the bucket, the store keeping its size for the quota. A copy that doesn't reach the bucket
    undoes the write, so the device tries again. The server then never serves site files itself.
  - **Stateless roles as a function** (`coulomb/serverless.py`: AWS Lambda behind a function URL
    or an API Gateway HTTP API, configured from the environment; tests in
    `tests/test_serverless.py`): inbox, prekeys, sequencer, witness, push and host, on a shared
    Postgres store. Instances share nothing else, so any number answer side by side. A mailbox
    `wait` is capped at 5 s there (a function is billed while a request is open): devices on it
    use a platform channel instead.
  - **A server for the rest:** the web front end (signed-in accounts sync in memory) and the
    aggregation roles (their read state), and long-polling mailboxes.

  **A throwaway server for trying things out with friends:** `coulomb-serve --dev DIR` runs every
  role with open enrollment. Its key and its SQLite store live in DIR, so deleting DIR starts over,
  with everyone's sites and accounts gone. The server also takes these options and commands:
  - `--invite NAME` (repeatable) prints invites at start; `coulomb-serve invite NAME --dev DIR`
    makes more while it runs.
  - `coulomb-serve sites --dev DIR` lists the sites, and `coulomb-serve drop NAME --dev DIR`
    deletes one.
  - `--host 0.0.0.0 --public-url http://<LAN or Tailscale address>:8080/` makes it reachable by
    others; plain http is accepted only for private addresses.
  - `--tls-cert`/`--tls-key` serve https directly.
  - Every response carries CORS headers, so the browser build can use the server.

| You want | You run | You may borrow (never required) |
|---|---|---|
| Just a site | a static host (GitHub Pages) | nothing: messages, groups and polling work on it alone (C.L.0) |
| Phone notifications, no storage | + a push service (`--roles push`: nothing lasting stored) | — |
| Private, fast messaging | + inbox, prekeys, sequencer (one process with SQLite, or serverless with KV) | a witness or two |
| Everything | content host, relay, every service, the query layer, on Postgres or the filesystem | — |

**Whose is what.**
- An identity's own: its inbox, prekeys and content host.
- A group's: its sequencer, chosen by the group's creator.
- A reader's: push services, witnesses and query services, configured on the device.
- Only the first two are listed in the authority. The push service stays out of it: a public
  list would tell everyone which service wakes you.

### C.L.3 Order of work

1. The state interface, many tenants, and `coulomb-serve` with roles. **Done** (C.L.2), with the
   requirements of C.L.0: static-tier groups in the app and the app's polling loop.
2. The push service, wake tokens, the app's sync loop, and wake calls from the inbox and the
   sequencer. **Done**, with the 10-minute retry of C.B.9.
3. The sequencer relay. **Done.**
4. The content host. **Done.**
5. Public rooms (C.O). **Done**, as pointers on the sequencer.
6. The query layer: designed in C.A, with its own order of work (C.A.8).
7. A purging CDN in front of the content host. **Done** (`coulomb/cdn.py`, `--cdn` or
   `COULOMB_CDN`, the API token in `COULOMB_CDN_TOKEN`). Nearly everything a site serves can stay
   at the edge until it changes, and each publish already knows exactly which paths changed.
   - **Lifetimes.** With a purger, `Cache-Control` adds `s-maxage` (shared caches only), so the
     edge keeps pages, the feed and objects for a year while browsers keep today's short
     lifetimes. Content-addressed files stay `immutable` everywhere. The bucket's objects get the
     same header, so R2 or S3 behind the CDN works alike. Without a purger nothing changes.
   - **Purges.** After each write batch the host purges the changed paths that aren't heads or
     new content-addressed files (a page's folder URL with its `index.html`). Moderation purges
     what it withholds (content-addressed files too), and a suspension, a block or dropping a
     site purges the whole site by prefix. Cloudflare (URL purges 30 a call, prefix purges) and
     Bunny (URL and wildcard purges) are supported.
   - **Off the request path.** A thread sends the purges; repeats coalesce, more than 10,000
     waiting become one prefix purge per site, and a failed purge is logged and dropped (the
     write stands; the edge serves the old copy until it expires or the path is purged again).
     A function instance purges before it answers.
   - **Heads** aren't purged: they're kept at the edge for 5 s (`EDGE_HEAD_S`), and readers'
     cache-busting suffix (`?_=`) is now rounded to 5-second windows. Readers polling one site
     share a cached copy, from a CDN or a static host such as GitHub Pages, at most 5 s behind;
     the head relays (C.A.3) still say what's new sooner.
   - The signed-in web app (`/app/`) stays uncached.

### C.L.4 The open web: feeds, IndieWeb and bridges (partly implemented)

A coulomb site is a static web site, so the open web's static-friendly standards cost almost
nothing. The ones that need a live server use either a service the user picks or one of our roles.
Each optional piece is off until the identity turns it on (`MicroblogApp.set_syndication`, the
**Open web** settings). It is stored in the personal box, so every device uses the same settings.

| Standard | What it does | Cost here | State |
|---|---|---|---|
| Atom | Feed readers poll `feed.xml`. | One derived file, re-rendered when posts change. | **Done** (now with author, `rel=self`) |
| JSON Feed 1.1 | The same feed as JSON. | One more derived file. | **Done** (`feed.json`) |
| RSS 2.0 | The older feed format. | Readers that take RSS also take Atom. | Skipped |
| microformats2 (h-card, h-entry) | Classes in the HTML that mark the author, each post, its link, time, text and photos. | Class names on the existing markup. | **Done**, always on |
| WebSub | Push for feeds (below). | One POST to a hub after a publish that changed the feed. | **Done** (opt-in) |
| Webmention, sending | Notify pages a post links to (below). | Fetch each linked page, POST to its endpoint. | **Done** (opt-in) |
| Webmention, receiving | Accept replies and mentions from other sites. | A live endpoint: this server's `webmention` role, or webmention.io; the app reads either one's jf2 feed (C.AP.9). | **Done** (opt-in) |
| Bridgy Fed | Makes the site a fediverse (ActivityPub) and Bluesky account. | `u-bridgy-fed` link plus a webmention per new, edited or deleted post. | **Removed** (C.AP.10): it keys accounts by domain, and hosted sites live at a path |
| ActivityPub, native | Be a fediverse server ourselves. | An actor, inbox, outbox, WebFinger and signed HTTP delivery to every follower's server: a live service with per-follower state. It also needs moderation. | Not started (a future `activitypub` role) |
| AT Protocol (Bluesky) | Bluesky's network. | A PDS and repository signing: a parallel identity. | Not started |
| Nostr | Signed events sent to relays. | Its own keys (secp256k1) and a relay connection on each post. | Not started |
| IndieAuth | Sign in elsewhere with your site's URL. | An authorization endpoint: a live server. Our hosted server could provide it later. | Not started |
| Micropub | Post from third-party IndieWeb apps. | A token-protected endpoint that turns requests into `post()`. Only makes sense with IndieAuth. | Not started |

**WebSub** (W3C; formerly PubSubHubbub). Feed readers poll a feed, perhaps hourly. With WebSub
the feed names a *hub*, and readers subscribe there. After publishing, the site sends the hub one
"this feed changed" ping. The hub fetches the feed and pushes it to every subscriber at once.
Public hubs are free (e.g. Google's `pubsubhubbub.appspot.com`), so a static site gets push
delivery with one POST per publish. We ping only when the feed's rendered bytes changed: the
digest of `microblog.atom@1` is kept in device metadata.

**Webmention** (W3C). It is a cross-site "@mention" or reply notice. When post A links to page B,
A's site finds B's endpoint (a `rel=webmention` link) and POSTs `source=A&target=B`. B's server
fetches A, checks that it really links to B, and can show it as a reply, like or mention. It reads
the microformats to tell which, which is why the classes above matter. Sending fits our model: it
runs after a publish, for public posts newer than the last ones sent, and starts from the moment
it's turned on, so turning it on doesn't re-send old posts. Receiving needs a live endpoint, so a
static site names a service such as webmention.io; the app reads either receiver's feed (C.AP.9).

**Sending, as the Recommendation asks of a sender (2026-12-27).**
- **Each post as chosen.** The composer (posts, articles, the edit form, a reply elsewhere) has a
  Webmention box, shown once the draft links somewhere (app.js; always without scripts), ticked as
  the `mentions` setting says: the setting is only the default. What a post's author chose is kept
  on the device that wrote it (`syndication.choice`; `App.post(..., webmentions=)`,
  `App.webmentions_for`). A reply to a page elsewhere is ticked whatever the setting: telling that
  page is what it's for. The Preview says which linked pages take webmentions ("Webmentions to
  …"), found as sending finds them (`syndication.ENDPOINTS`: kept a day; a preview's lookups are
  limited to 60 an hour per account and 10 a minute per site, like link cards).
- **Discovery:** the page's HTTP `Link` header first, then the first `<link>` or `<a>` in its HTML
  whose `rel` includes `webmention` (HTML comments skipped; an empty `href` is the page itself),
  resolved against the page's address after redirects (at most 3, each checked again).
- **Updates:** an edited post is sent again to every page it was sent to before, those it no longer
  links to included, so they can take it down (`syndication.sent_to`, the pages last told of each
  post, 5,000 posts kept). Pages of my own site aren't sent to.
- **Deletes:** when a deleted post's page leaves the site, the pages told of it are told again; the
  page answers 404 (a static host can't answer 410), which receivers take as gone (ours does).
- **Another device's change (2027-01-01).** What was sent is each device's own, so before a device
  edits or deletes a public post it adds the pages the post links to then to those told of it
  (`App._told_before`): a post sent from the phone and deleted on the laptop still tells its pages.
- **How it went (2027-01-01).** The app marks my post with how its webmentions went, from this
  device's sends (`App.delivery`, device state `syndication.delivery`, 2,000 posts): one small
  muted mark after its time, the worst of its pages' ("!" not sent, "…" sending, "✓" sent), and a
  line per page on hover, or tapped (a `details`: a phone has no hover; closed as the ⋯ menu is).
  None when its pages take no webmentions. Only the pages it links to
  now; never on the site.
- **Salmention (2027-01-01).** A post page lists its direct replies, mine, those I follow and those
  from elsewhere I show, as hidden `u-comment` links inside its h-entry. When they change (a
  digest of `microblog.replies@1`, `syndication.answers`), the pages the post was sent to are sent
  it again, so a page it replied to can show the reply to the reply. A page re-rendered for any
  other reason (the profile, the look) sends nothing.
- Not done: a withhold by the server's moderators sends nothing (the host, not the account,
  removes the page); an edit by a limited device, which doesn't publish, is sent by the one that
  does, which knows only the pages the post links to now; whether to send (`syndication.choice`)
  is still the writing device's: another one goes by the setting.

**Safety.** Only public posts are sent (circle posts never are). Every request a page or a hub URL
names (finding the endpoint, each redirect, the POST) is https to a public address, checked on the
connection itself (`transport.public_fetch`), so a page can't make a server post into its own
network, not even through a name that resolves elsewhere when connecting. Before 2026-12-27 a
hosted account's sends had no check at all (its fetcher had no `allow`), and discovery checked
names separately from connections. A device that may reach its own network sets `private_ok` on
its fetcher; none does yet. The hub and receiver
addresses must be https. Everything is best effort: failures are logged and never fail a publish.
Mention discovery runs in the publish round, so a slow linked page delays that account's next
round by at most its timeout.

### C.L.5 A static site with JS: search, endless lists, in-place browsing (implemented)

Every page stays complete static HTML. With scripts on, `site.js` (`microblog/site_js.py`, one
same-origin file; the page CSP allows `script-src 'self'; connect-src 'self'` and nothing inline)
adds:
- **Search.** `search.json` names the newest *search shard*. There is one shard per feed page
  (`search/<page>.json`: each post's path, time, text and tags), and each names the next older
  one. Shards are listed with their feed page's files, so a new or edited post rewrites its own
  page's shard, plus `search.json` when it starts a page. That is O(change), and a shallow device
  routes them like pages. The reader fetches shards newest first, a step ahead, and shows matches
  as they arrive, up to 100. `#tag` terms match tags; other words are substrings. That's a scan,
  not an inverted index: fine for one person's site, which has at most tens of thousands of posts
  and a few MB of shards. A term-sharded index would read less but would rewrite many shards per
  post.
- **Endless lists.** Near the end of a list, the page behind `rel=next` is fetched and its cards
  are appended. Links are made absolute, because pages sit at different depths.
- **In-place browsing.** Site links are fetched on hover and, on click, swap in the header and
  `<main>` with `pushState`. Back and forward work, and the page doesn't reload.

Scripts don't run on pages that `coulomb-serve` serves. `/s/<name>/` shares the app's origin, and
the sites address (`--sites-url`) is shared by every site on it, so both are served with
`sandbox`, and readers get the plain pages there. A static host such as GitHub Pages, a bucket
served directly, or the user's own domain runs the script.

### C.L.6 Keys a web user keeps (survey; the first steps implemented)

**What the hosted web front end holds today** (checked in code). A web account is one ordinary
device on the server (`coulomb_app/hosted.py`, `Repo.new`). It holds every key that device has:
- in `keys.sealed`: the **controller** (authority changes: devices, locations, services, box
  rotation) and the publisher's **admin cert**; the **writer** and **publisher** (they sign
  commits and publishes); the **box keyring** (opens the personal box: private follows, mutes,
  settings, room and circle joins); and **dbox** (receives the keyring when it rotates);
- in `dm.sealed`: messaging state, meaning the PQXDH identity and prekeys, Double Ratchet
  sessions, and MLS group states and key packages for rooms and circles;
- in `dm.sqlite`: message history, each row sealed, with lookups as keyed hashes.

All of it is sealed under the account's master key. That key is random and wrapped by a key
derived from the password (see "Passwords" below). While someone is signed in, the master key
is in the server's memory, and background sync keeps using it. A remembered session's copy is
sealed under a key derived from the session cookie. So whoever runs the server can act as any
account while it is signed in, or whenever it can capture a password at sign-in: it can post,
read DMs, rooms, circles and private follows, and add or remove devices. The **recovery keys**
that `Repo.new` makes were discarded at web signup, so nobody held them and a web user could
never take the identity back. **Fixed:** signup now shows the recovery key once
(`/app/recovery`), and the server keeps no copy. Recovery makes a new controller generation and
ends every other writer, including the server's device.

**Passwords** (implemented). The password never reaches the server. The browser (`kdf.js`)
derives `S = scrypt(password, salt, N=2^15, r=8, p=3)`, OWASP's parameters (32 MiB, hard on
GPUs), and from it two keys: `server = HMAC(S, "coulomb-web/v1 server")` and
`browser = HMAC(S, "coulomb-web/v1 browser")`. Only the server key is sent; it unwraps the master
key in `master.web` (`{"kdf": params and salt, "wrapped"}`). The browser key never leaves the
page and is reserved for C.L.7. Signing in first asks `POST /app/kdf` for the name's params; an
unknown name gets made-up params that are the same on every ask (salt = HMAC of the name under a
server secret), so the answer doesn't say whether the account exists. Without JS the form sends
the password and the server derives the same server key, then forgets the password. Accounts
from before (PBKDF2-SHA256 in `master.wrapped`) answer `{"kdf": "password"}`, so the browser
sends the password once and the server converts the account. The server can still guess
passwords offline against `master.web`, which no scheme with a server-held wrapping avoids; scrypt
makes each guess cost 32 MiB of memory.

**The threat model** (decided). Users trust the server to some extent: a compromised server
that serves the page malicious code is out of scope, and the server may know who you follow so it
can aggregate for you. Within that, a breach or misuse of the server (its disk, backups, memory,
a curious admin, a demand for stored data) should not expose private content: DMs, rooms,
circles and message history. That is C.L.7.

**What the server needs a key for.** Signing posts and publishes (writer, publisher), opening the
personal box (box keyring), reading and sending DMs, and MLS upkeep for rooms and circles
(messaging state).
Pages are rendered from plaintext, so rendering needs whatever made that plaintext. Changing
devices or services needs the controller.

**The options.**

| Option | What the user keeps | What the server can still do | Verdict |
|---|---|---|---|
| Recovery key held offline | The recovery key | Everything while you're signed in, but you can revoke its device and move your identity, and every signed act is in your public log | **Done**. Cheap and bounds the damage; doesn't prevent it |
| Controller off the server | The controller, in the browser: a passkey's **WebAuthn PRF** output → HKDF → Ed25519 seed, used only when an admin act is needed (add/revoke a device, change services, rotate). WebCrypto Ed25519 (current Chrome, Firefox, Safari) or a small JS signer | Post, publish, read the box and DMs (it still holds the writer, the keyring and messaging state), but it can't add devices, change where you live, or lock you out. Its device is already a scoped, revocable grant (C.P), so revoking it ends what it can do next | **Next step**. The hosted device becomes a non-admin device; the authority changes it prepares are signed in the page |
| DM and box keys in the browser too | Messaging state and the box keyring, unwrapped only in the page with a key from the same PRF secret | Store and relay ciphertext and publish what you signed. It can't read DMs, private follows or circles. Notifications can't show previews; the server can't search or render private content | That's the in-browser app: run the client in the page (the Pyodide build, 477028d) with the server as storage and services. Nothing smaller keeps it out of private content |
| Every post signed in the browser | Writer and publisher too | Nothing in your name without you present: no background publishing, retries or scheduled upkeep | Same as the in-browser app |
| Threshold keys (FROST for Ed25519, 2-of-2 or 2-of-3) | A share | Nothing alone, but every signature needs your share online, so it's browser signing with an extra round trip | **Not worth it.** The recovery policy already does k-of-n at the policy level (C.P), with plain keys, which is simpler. FROST would only matter if the identity format required one public key |
| Proxy re-encryption | A re-encryption key per reader | Turn ciphertext for you into ciphertext for someone else without reading it | **Doesn't fit.** Sharing is already per-recipient HPKE and MLS. PRE solves delegated forwarding, not "work on my behalf without seeing" |
| Homomorphic encryption | Everything | In principle, compute on ciphertext | **Impractical, plainly.** FHE is 10⁴–10⁶× slower than plaintext for this kind of work, can't produce signatures, and the result must still be decrypted to show you a page, so the browser does the real work anyway. No production system renders feeds or decrypts messages under FHE |

**Recommendation.** First, keep the recovery key with the user (done). Next, move the controller
into a passkey-derived key in the page, so the server holds a revocable, non-admin device.

**The controller in a passkey (built, 2026-12-27).** Settings → Sign-in → "Keep it in a passkey"
(offered once the account has a passkey with PRF). The page asks the passkey for a secret under a
salt of its own (`coulomb-web/controller-prf`, not the one signing in uses, so the server never
sees it at sign-in). The server makes a random key, keeps it wrapped by that secret
(`controller-passkey.json`: which passkey, and the wrap), seals the controller under it
(`Profile.keep_controller_away`, `Repo.keep_controller_with`), and revokes its own device key's
admin power (it still publishes: `revoked` with the publisher grant kept), so no admin cert,
kept anywhere, signs for it again. From then on an admin action (devices, services, addresses,
handles, aggregation, box trust...) answers "Confirm with your passkey": the same form again,
which the page sends with the secret; the server opens the controller for that action only
(`Profile.controller_given`) and forgets it. Background upkeep that needs an admin waits
(`Repo.admin_now`): a stale box is proposed for, not replaced. That passkey can't be removed
while it keeps the controller; the recovery key still replaces the controller as before.

What this buys, and what it doesn't: a copy of the server's disk, a backup, or its memory between
actions can't add a device, move the identity or lock its owner out. The key is in the server's
memory during an action, so a server compromised while its owner acts could act too, the same as
the page's code that it serves could (C.L.6's trust in code delivery). Signing in the page would
change only that, and needs the authority's encoding in JavaScript; not done. That
is the biggest gain for little code. After that the honest line is the in-browser app: a server
that renders your private pages can read them, so keeping it out means rendering in the browser.
The derived-views rule (site HTML never on the app origin) stays either way. The web front end's
docstring already says it is a convenience for testing, and it should keep saying so until the
second step lands.

### C.L.7 Private content in the browser (implemented, behind --web-browser-device)

**Goal.** Under C.L.6's threat model, the hosted server keeps posting, publishing, following and
syncing for an account, but it can't read the account's DMs, rooms, circles or message history,
from its disk, backups or memory. The encryption is unchanged: the same PQXDH, Double Ratchet,
MLS, X-Wing and circle keys. Nothing here is special to the web in the protocol: a web account
becomes two ordinary devices under C.K's rules, and what's left is plumbing for a device with no
disk of its own.

**Two boxes** (implemented: `coulomb.box.OwnBox`, `Repo.own_box`, `Repo.mine_box`). The personal
box key did two jobs. Others use it to reach the identity (circle keys and welcomes are wrapped to
it; DM pair tags come from its tag key), and the identity's own devices keep private settings in
it. A server that holds it can read circles. So:
- the **box** (unchanged format, `authority.box`) is the private one, held only by devices trusted
  with it (C.K.2). It keeps what others send the identity and history backups: circle keys and
  welcomes, MLS welcomes and rejoins to our own devices, `coulomb.dm-history@1`;
- the **own box** holds what every device reads, the server's included: private follows, mutes,
  drafts, labelers, the microblog's and chat's settings. Nobody else ever encrypts to
  it, so it isn't in the authority and its keys are symmetric: a keyring of
  `[key id, 32-byte key, made at]`, delivered to each device's `dbox` in a `coulomb.keyring@1`
  record with `"box": "own"` (on grant, and a new key to the remaining devices whenever a device
  is revoked). A record is a `coulomb.sealed@1` with `"seal": {"own": key id}`, its body
  ChaCha20-Poly1305 under `HKDF(key, nonce)`, listed under the tag `HKDF(key, "tag")`. The newest
  key seals. An identity from before gets its first own key from an admin device, which also
  moves the apps' records there from the box (`Repo.mine_box(move=types)`).

**Two devices per web account.**

| | Server's device | Browser device |
|---|---|---|
| Grant | writer, publisher, admin; `"box": false` (C.K.2) | writer with an inbox (it can't publish to the locations); trusted with the box |
| Holds | writer, publisher, controller, own keyring, its `dbox` | its writer and device key, `dbox`, box keyring, messaging state, history: all in `private.sealed` |
| Does | posts, follows, syncs and publishes; publishes the browser device's signed commits; rotates the own box; marks the box stale and adopts proposals (C.K.3) | encrypts and decrypts DMs, rooms and circles; makes `devkeys`, prekeys, key packages and circle steps; proposes box keys |
| Renders | public pages, Home, profiles, settings | chat, room and circle pages (`web_chat`'s Python, in the worker) |

The browser device signs its own records, so the server can't forge its messages, and its
`devkeys` are its own, so nobody's DMs reach the server. One browser device serves every browser
of the account: browser storage gets cleared, and a device per browser would pile up dead devices
and lose history.

**The browser device's vault** (implemented server side: `coulomb_app/browser_device.py`). Its
private tier (C.K.4), sealed under the browser key (C.L.6), which the server never sees, kept by
the server as named chunks (`<account>/browser/state.sqlite`) with one version number. A change
rewrites only the chunks it touches (the state, a page of history), so nothing costs in
proportion to how much was ever said.

**Leases: one writer at a time.** Several browsers open the same device, and ratchet and MLS
state must never fork. The server is the serialization point (trusted for availability, not
secrecy):
- a browser takes the lease (`POST /app/private/lease` → `{token, version, chunks: {name: size},
  wid, inbox}`); taking it ends any other holder's lease. Within one browser, Web Locks keeps it
  to one tab. `chunks` reads chunks by name;
- every change (`POST /app/private/change`) carries the lease token and the version it started
  from: chunks to put and drop, the browser device's files (its commits and objects, what its
  `Repo.publish` writes) and, optionally, what it reads. The server's device first pulls the
  commits from the inbox as it will be (refused if they don't verify or fork); then the chunks,
  the version and the files go in one transaction. Otherwise nothing changes (409 for a stale
  lease or version). A refused browser drops its copy and takes the lease again, so a stale
  state never sends;
- `POST /app/private/device` grants the browser device once (trusted with the box, its inbox
  `/app/inbox/<account>/`, which any builder can read);
- requests and answers are CBOR; the session's CSRF token comes in an `x-csrf` header;
- receiving is a change too: the browser reads new sealed records, opens them, and writes the
  advanced blob back the same way.

**Selections and the mirror.** The browser device gives the server the selections it reads (pair
tags, group and circle tags), as `reads` in a change; the server syncs peers under them as it
syncs follows (a projection of its app, `Reads`), and `POST /app/private/feed` serves the
browser what changed since a cursor of the store's change log: the identity's keyrings, sealed
records, device keys, transfers and box proposals, everything of the people it reads, and their
envelopes (from scratch when the log no longer reaches back). The browser keeps them in an in-page
`Store`, so the messaging code (`coulomb.dm`, `coulomb.circle`, `microblog.circles`) runs
unchanged against a `Repo` whose store is that mirror and whose commits go to the server.

**What's lost while no browser is open.** MLS upkeep (commits for joins and leaves, key updates)
and replenishing prekeys wait for the next visit; MLS tolerates this and prekeys are kept in
batches of 20. Notifications say only that something arrived, until a service worker can take
the lease to show a preview. Searching messages happens in the browser.

**Switching an account over** uses only C.K's operations. At the next sign-in after this ships:
the server grants the browser device (trusted), delivers it the box keyring and transfers the
history (C.B.7); the browser seals its private tier as `private.sealed`. Then the server drops its
own device's box trust (`set_device_box`), deletes its private tier and messaging state, and the
box goes stale, so the browser device proposes a new box key (C.K.3), which rotates circle keys
as any box rotation does. The server's old DM sessions end; peers reach the browser device
through its new `devkeys`.

**Order of work.** (1) The own box (done). (2) Device trust, box proposals and vault tiers in the
core (C.K; done). (3) Server side: the chunked state, leases, the change endpoint, the inbox,
selections and the cursor feed (done). (4) The worker: the in-page mirror store, the messaging code against it, and the
message pages rendered there. Done: the browser device's Python (`coulomb_app/page_device.py`:
its keys and private tier kept on the server as 64 KiB blocks sealed under the browser key, only
changed blocks sent; the mirror filled from the feed; its own chain pulled back from its inbox;
messaging's upkeep; one change per round), tested in-process against the server. The page's
shell (`--web-browser-device`, off by default): a SharedWorker (`page_worker.js`) shared by the
site's tabs boots Pyodide (from `--web-pyodide`, default jsDelivr) and our Python (served as one
zip) and runs the device, syncing while a page is open. The device's state is sealed under a random
state key, itself wrapped by the browser key ("wrap"); a password change stages "wrap.next" for the
new key. Between page loads the browser key stays in the worker, and in sessionStorage wrapped by
a non-extractable WebCrypto key kept in IndexedDB. The message pages are drawn in the worker
(`coulomb_app/page_shell.py`): the web front end's chat part, unchanged, over a `Profile` bound to
the browser device, with stand-ins for the few pieces of the server's shell it uses. app.js asks
page.js first for every page and form under /app/; the chat part's pages and actions are answered
from the device (an action's commits go in the same round's change), the rest by the server. The
feed also carries the account's follows and profile (the server's device makes them; replying
needs the follow). Tried in Chrome: a message from another account listed and opened from the
device, a reply sent from its composer. Images in messages are opened by the device too
(`Shell.media`, shown as blob: URLs); the chat part's settings were already in the own box. The
worker also runs the social part's circles (`/app/circles`, `/app/circle/...`, the `circles/*`
actions, posting from a circle's page): their keys are the browser device's. For a switched-over
account the server sends "Opening…" for those pages, and page.js asks to sign in again where the
browser has no key. Where there's no SharedWorker (Chrome on Android) the device runs in a worker
per page. The `/app/private/` endpoints answer only with `--web-browser-device`.

**How much each device is trusted is the user's choice.** No setting is imposed: someone running
their own server can let it read everything; someone on a server another person runs and moderates
may not. Adding a device (the app) asks "How much do you trust it?": fully (admin and the box),
with messages (the box), or with posts only (neither). An admin can change the box trust of each
device later, but never drop the last box-trusted device. A web account answers the same question
for the server at sign-up and on Devices: "full" keeps messages on the server's device with no
browser device; "posts" is the switch-over above. Going back to "full", the browser device delivers
the box keyring and seals its history to the server's device, which then takes it in, revokes the
browser device and replaces the box key it held.

**Since done (2026-12-27).** Where there's no SharedWorker, one tab holds a Web Lock and runs the
device's worker; the others ask it over a BroadcastChannel (and the next tab to take the lock
starts it again with the key it keeps), so tabs no longer take the lease from each other. The
browser key lives per browser session (sessionStorage) unless signing in with "Stay unlocked on
this browser", which keeps it the same way (wrapped by the IndexedDB key) in localStorage until
signing out: no password on the next visit, at the cost that whoever can open the browser's
profile can open the messages, the user's choice. Signing out forgets it in either case. Home shows
no circle posts for anyone (each circle's are on its page), so that's no gap of this mode. (5) The switch-over (done, without moving history: no live server holds messages worth
keeping). Granting the browser device is the switch-over: the server's device drops its box trust
(`set_device_box`, which now also deletes the device's messaging state, history and circle keys),
the box goes stale, the browser device proposes a new key and the server adopts it. A device not
trusted with the box keeps no messaging or circle state at all (saving is skipped; making a circle
says why). The server's chat pages are empty until the page's device draws them. (6) Push without content (done). The lease names the server's push service; the browser device
registers with it, and each change carries its mailbox, so a wake-up syncs the account and tells
open pages to look (their device syncs first: DMs come from its inbox, which it reads itself). The
Chat badge counts from the device. With notifications turned on (a button on the chat list, where
the browser can), the device's wake channel is this browser's Web Push subscription: the service
worker (`/app/sw.js`) has open pages sync, and with none in view asks them what to show: their
device draws it from what it reads (`page_worker` "notice"), as the chat setting "previews" says
(only that something came, the default; who it's from; or who and what: a lock screen shows it),
and nothing of it reaches the server. With no page open, "New message" and nothing more (a worker
can't unlock the device without one). Accounts the server holds use the same setting for what
`/app/notify/what` answers. The same worker is registered on every server, with or without
browser devices: it makes the front end installable (manifest, icons: `coulomb_app/pwa.py`), and
it caches only hashed files (`?v=`) and an offline page, never a page. Offline reading would need
the browser device's state, which is leased from the server, so it isn't offered.

The feed is a consumer of the store's change log, with a cursor that never goes back (it had used
the log's newest entry, which pruning resets, and resent everything each time).

---

### C.L.8 The web app with no server (implemented)

The web front end's pages (`hosted`'s shell, `web_social`, `web_chat`) also run with no
server at all: a folder of static files (`python -m coulomb_app.static_build OUT --base
/path/`, or `scripts/build.py web`) put on any static host, GitHub Pages included.

- **The device is the browser's.** A worker (a SharedWorker for the app's tabs; elsewhere a
  plain worker, one tab at a time by a Web Lock) runs Pyodide, our Python and an ordinary
  `Client` over IndexedDB (`static_worker`). It holds every key, locked by a passphrase
  (`PassphraseMaster`), and publishes the site itself (`GitHubTarget`, or a Coulomb host
  from an invite).
- **The pages are the server's pages.** `StaticWeb` is `hosted.Web` for one local account,
  without sessions, passwords, the content host or moderation; its own pages are setup
  (start, add this browser with a code, recover), unlocking and Publish (destinations).
  The page's script (`static.js`) answers requests under the app's folder through the
  worker, as a server would answer /app/..., so `app.js` works unchanged (it takes the
  folder from `window.coulombBase`). Images in pages are opened by the worker (blob: URLs).
  The events long poll is asked again every few seconds until something changes.
- **Addresses.** Every page has its own address under the folder; `404.html` is the app too,
  so opening one (or reloading) works on hosts that serve 404.html for missing paths.
- **Background.** The worker's `tick` (every 5 s) fetches what's new when due (20 s with
  a page open) and publishes what's saved, retrying with backoff. An action's changes are saved
  (and the worker's files persisted to IndexedDB) and its page comes back at once; the next tick
  publishes them, with whatever else was saved by then, in one commit (as a server's
  publish_soon: write buffering). A tab closed first leaves them saved, published next time.
- **Copies, and updating them** (`deploy`). On GitHub Pages a copy is in its site's own
  repository, in app/ (the site at its root, which never links there), and its 404 page at the
  root too (Pages serve the root's alone): one repository, one token. GitHub's uploader takes
  files, not folders, so the zip is flat and uploaded to the root; at Start (before the identity
  is made, so a failed move leaves Start to try again) the copy moves itself into app/ in one
  commit, its files at the root taken out but the 404 page, and the site is then published there;
  the recovery key's page links on to app/, where it's unlocked once more (a new worker). A copy
  at the root of its site's repository once set up (a zip uploaded over the site) moves the same
  way when opened there and unlocked, the site's own files at the paths it was uploaded over put
  back (from the store) in the same commit; the page then links to app/. A copy's files are the same
  in every folder: the worker finds the bundle beside itself, and the pages their folder
  (index.html its own, noted in localStorage, any noted folder it's in dropped: moved from; 404.html, served at any address in the
  repository, the longest noted that the address is in, else its first app/, else it isn't the
  app's: "Not found."). A copy in app/ of a github.io site fills in Start's repository and site
  address from its own, and says whose it is, with a link to its source's guide to one's own (for
  a visitor who finds it). `version.json` lists the files (the pages aside) with their hash (the
  version), `source` (where the copy is updated from) and, once updated, its repository and
  branch. A copy starts as a zip uploaded to a repository its owner made, with Pages on (README:
  the guide), so no token goes into a page someone else serves; the token the copy keeps for its
  site (Contents) is the one it updates itself with. Zips and sources: a release (a tag
  `release/*`: the `static app` workflow makes it, the zip on it, the guide and the files on the
  project's Pages; nothing built is committed) or a server's /static-app/ (`--web-static-app`:
  the zip, files with CORS; copies installed from a server keep in step with it). An update is
  fetched from `source`, checked against its version, and written in one commit to app/ (the
  site's files left as they are), with what the old version listed and the new one doesn't taken
  out; the bundle is the same bytes for the same code, so the version is too. Trust is the
  source, as it is already: it is the code you run. A Pages setting the token can't reach is
  taken as done.
- **Chat** is all there: messages and groups (sealed, no live service) and public rooms, a room
  with no sequencer read from its people's sites (C.O).
- **Not yet:** a folder on this device as a destination (`webfolder`: needs a picker),
  Web Push wake-ups, and the server's directory of everyone (here what's read is what's
  followed).

### C.L.9 Scripts and bots (implemented; an HTTP API later)

The app's pages, the browser's worker and `coulomb-app`, the command line, call the same methods
(`coulomb_app.api`). Each method is marked `@api(needs=...)` with the one kind of thing it does:

| needs | what it allows |
|---|---|
| read | public things and the device's own state |
| read-private | messages, circles, timelines, drafts, follows |
| post | posts, edits, deletions, reactions, reposts, labels, reports, the profile |
| message | messages, groups, rooms, circles |
| follow | follows, mutes, labelers |
| sync | fetching and publishing |
| settings | settings, services, site addresses |
| devices | approving, trusting and revoking devices |
| secret | anything that makes, shows or uses a key, a code or a credential |

There's no default, so no method is callable without saying what it needs.

`coulomb-app call METHOD name=value…` refuses a method whose kind isn't allowed (`--allow`; by
default everything but `secret`). Arguments that hold secrets come from files or stdin
(`name@=FILE`), never argv. Results are JSON, and exit codes tell refusals apart: 2 bad usage,
3 locked, 4 not allowed. The device unlocks with the OS keyring if there is one. Otherwise its
passphrase comes from a file only its owner can read (`COULOMB_PASSPHRASE_FILE`), from systemd's
credentials, or from a terminal prompt; never from an argument or an environment variable's value.

**Scripts and bots aren't special.** One with its own account is an identity like any other
(`call create_from_invite`), and it posts, follows and messages through the same methods. One
that acts for you is one of your devices (`coulomb-app join` with a code from Devices). It may be
limited when it's added: "only post", "only message" or both. A limited device gets a **scoped
writer** (C.D) for those record types: the microblog's, or the messaging ones (sealed records,
device keys, `dm-*`, `mls-*`). It can't delete, it's never an admin, and it gets the box only for
messages. Every reader enforces those limits, not the device. A scoped writer gets no publisher
grant, since a publisher's builds could carry anything. So a limited device uploads only its own
writer's files to the home, and the identity's publishing devices pull those when they sync and
build them into the site. It holds the site's credentials like any device. With them it could
overwrite or delete site files, but it couldn't forge anything a reader accepts. Revoking it is
like revoking any device.

Later, for a bot that runs elsewhere and has no device of its own: `POST /api/v1/<method>` on
`coulomb-serve`, with bearer tokens limited to a set of `needs` kinds. The tokens would be
random 256-bit values stored hashed, shown once, expiring, rate-limited, logged and revocable.
They would never use cookies (so no CSRF) and never appear in URLs.

## C.A — Aggregation: head relays, queries, caches, lists and labels (implemented)

**Status:** core implemented (2026-12): `coulomb/aggregate.py`, the `heads`, `query` and `cache`
roles of `coulomb-serve`, readers' use in `microblog.App` (`aggregator`, `more_replies`), tests in
`tests/test_aggregate.py` and `tests/test_search.py`. Everything in C.A.8 is done. This is
layer 4 of C.L. It borrows
Bluesky's split between a relay, feed skeletons, an AppView that serves reads, lists and labelers.
It also takes the lessons Matrix operators report from automatic replication and moderation added
late.

**Goals.**
- **Readers stop polling every author,** and an author's storage is read about once per change
  per service instead of once per reader.
- **Nothing is copied automatically.** A service holds someone's data only if they consented
  (C.A.1) and its operator's trusted set includes them (C.A.2).
- **Every answer can be checked.** A malicious or broken service can leave things out or be late.
  It can't invent or alter anything, and C.L's rule holds: without it, things are only slower.
- **Little legal exposure by default.** Services hold pointers and signed heads unless the author
  allows serving copies. Deletions are followed, and moderation is part of each service from the
  start (C.A.6).
- **Each piece deploys alone,** as a `coulomb-serve` role.

### C.A.1 Consent: an authority field

```python
"aggregate": "index" | "serve"      # absent: neither
```

- **`index`:** services may watch the identity's heads, index its public index entries, and
  answer queries with pointers to them.
- **`serve`:** additionally, services may serve copies of its published immutable files (objects,
  tree nodes, packs) by digest.

Admins set the field like locations. It serves as a signed licence grant, and it's the reason a
service may hold the data at all. Withdrawing consent takes effect when services next read the
identity. A head signed under a newer authority makes them read it at once (II.13). Services hold
consenting identities' public data only: sealed records (C.B), pair-tagged entries and the box
are never indexed, relayed or cached.

### C.A.2 Trusted sets

A service indexes an identity only if it's in the operator's **trusted set** and has consented.
The set is the union of configured sources, minus blocks:
- **explicit:** identities the admin lists;
- **hops:** `{seeds, k}`, where people followed by the seeds, k hops out, are in. This uses public
  follows only; follows are private by default (C.B.6), so hops reach only people who publish
  theirs;
- **lists:** members of subscribed `trust` lists (C.A.4), whoever publishes them;
- **later:** web-of-trust scores (from vouches or labels).

Sources are pluggable, so new kinds can be added without changing the others. The operator caps
the set's size. The service publishes its sources, signed, in `/.well-known/coulomb.json`, and
answers "is X indexed here?", so what it covers can be inspected.

The web front end's directory ("Everyone", `coulomb_app/directory.py`) is already a small
aggregator: its trusted set is the content host's own sites. It becomes a query service with an
explicit source.

### C.A.3 The three services

**1. Head relay (`--roles heads`).** It keeps no content: per member, only the latest verified
head (a signed checkpoint, about 0.5 KB) and a log of changes over a bounded window.
- **Watching:** it checks members' heads at an interval of its operator's choosing, at one
  request per member per check (II.13). It also takes `ping(iid)` hints from members' devices
  after a publish. A ping costs only a fetch, and pings are rate-limited.
- **Answering:** `changes(cursor) -> {cursor, heads}` returns every member head that changed
  since the cursor; `head(iid)` returns one.
- **Readers register a wake token for changes** (layer 1), so they need not poll at all.
- **Readers verify every head** against the authority they hold, exactly as if they had fetched
  it from the author. A relay can withhold or delay but not forge. To limit withholding, readers
  still check authors directly at a slow rate, for example hourly.
- **Privacy:** a reader asks for all changes and filters for its follows locally, so the relay
  never learns whom anyone follows.
- **Cost:** an author with 1,000 followers polling every 10 minutes gets about 144k requests a
  day today. With relays, it gets about 144 per relay per day, or about none when idle if its
  devices ping. Each reader sends one request per interval for all its follows, or none with
  wake-ups.

**2. Query service (`--roles query`).** It answers across the trusted set with **skeletons**:
pointers, never content.
- **What it keeps:** members' verified `time` and `links` entries (II.9). These carry ids and
  timestamps, no plaintext, and their keys name reply targets, mentions and tags.
- **Queries:** replies to a post, quotes, reactions, mentions of an identity, a tag, and a
  timeline of the set or of a list. Results come in pages with a cursor.
- **An answer** is a list of `{entity, owner, entry, checkpoint digest, proof?}`. The proof, when
  asked for, is the tree path proving the entry against the owner's signed root, the same check
  as `verify_range`. Readers fetch the content itself from a cache or from the author.
- **What it enables:** replies and mentions from people a reader doesn't follow (the old
  "unknown repliers" gap), tag feeds, and an "Everyone" view across servers.
- **Full-text search comes later, behind a flag.** It needs a token index derived from post
  text: the one place a query service processes text. It answers with pointers only, and it must
  repack when a post is erased (II.9).

**3. Cache (`--roles cache`).** It serves immutable files by hash, for members who gave `serve`
consent.
- **Paths:** `/c/<owner>/<path>`, in the same layout as a site, for immutable paths only:
  objects, tree nodes, packs and commit packs. Mutable files (heads, identity, catalog) never come
  from a cache.
- **Readers list caches as extra locations for immutable paths,** tried before the author's own.
  Every file is checked against its digest, as from any location.
- **Filling:** it reads files through on demand, or prefetches when a member's head changes.
  Retention is the operator's choice.
- **Deletions:** when a new head shows a tombstone, the deleted entity's payload is evicted, as a
  reader would purge it (§5).
- **Media is off by default** (`--cache-media`), with size caps. Hash blocklists are enforced
  (C.A.6).
- **Files never change once written,** so responses carry long cache headers and a CDN can sit in
  front. This is the efficient core of the network: an author's storage is read about once per
  file per cache.

### C.A.4 Lists

One general record type, public, on its author's site like everything else:

```python
coulomb.list@1     {"name": text, "purpose": "trust" | "curate" | "starter" | "mute" | "block",
                    ?"about": text}
coulomb.listitem@1 {"list": EntityId, "subject": IdentityId | EntityId | blob digest, ?"note": text}
```

- **Items are records of their own,** linked `["listitem", list]`, so a list grows and shrinks
  with changes proportional to the change. Deleting an item removes it.
- **Subscribing** is a follow with the selection `links` prefix `("listitem", list)`.
- **Purposes:**
  - `trust`: sources for trusted sets (C.A.2);
  - `curate`: inputs to feeds;
  - `starter`: people to follow, offered to newcomers;
  - `mute` and `block`: moderation lists anyone can subscribe to, like Matrix's shared policy
    lists or Bluesky's moderation lists.

### C.A.5 Labels

```python
coulomb.label@1 {"subject": IdentityId | EntityId | blob digest, "value": text, ?"neg": bool,
                 ?"note": text}
```

- **Any identity is a labeler** by publishing labels on its own site; static hosting is enough. A
  labeler may also run a label service for speed. Labels are linked `["label", subject]`, so
  finding the labels for a subject is one range read.
- **Consumers choose:** clients and services subscribe to labelers, and map each value to an
  action:
  - for clients: hide, warn, or blur media;
  - for services: drop, or refuse a hash.
  
  A reversal is a deletion, or a `neg` label.
- **A label on a blob digest** lets a cache refuse a file without anyone looking at it again.
- **One labeler's work serves everyone who trusts it.** That's what makes moderation scale
  without a central authority.

### C.A.6 Moderation at every point

| Point | Enforces | Using |
|---|---|---|
| A content host | its own users' uploads: scanning, quotas, terms | the operator |
| A room's sequencer | the room's policy **before** it accepts a pointer: bans, rate limits, limits on new accounts | the room's moderators (C.O); like Matrix's policy servers, at the one place a room passes through anyway |
| Head relay, query service | which identities are in; dropping identities | trusted sets, `block` lists, labels |
| Cache | refusing files by hash; no media by default | hash lists (industry CSAM lists, its own), labels |
| Client | hide, warn, blur; images from people you don't follow load on a tap | the user's labelers and lists |

- **Reports** go through the inbox: an encrypted message to the labeler or moderator that a room
  or service names, carrying the subject and the reason.
- **Transparency:** a service may publish a signed log of what it removed and why.
- **Avoiding Matrix's failure modes:** content is never replicated onto servers that didn't
  choose it, so no operator ends up hosting a room's media by participating. A room's sequencer
  is its single point of policy, so a ban can't be dodged by going through another server.

### C.A.7 Legal posture (not legal advice)

- **Head relays and query services** hold signed metadata and pointers for consenting,
  trusted identities. That's closest to a search engine: delisting duties apply, and pointers to
  personal data are still personal data (the EU treats search engines as controllers). Consent
  and following tombstones cover most of this.
- **Caches** hold copies under the author's `serve` licence. They need notice and takedown (in
  the US, a registered DMCA agent), and they have reporting duties for illegal material. That's
  why media is off by default.
- **Encrypted content** is never relayed or cached by these services, so they can't be accused
  of wilfully not looking at what they carry.

### C.A.8 Order of work

Done: 1; 2 (`relay_sync`; wake registration through `watch`); 3, with block lists; 4, with
proofs (`proof: true`, checked by `verify_pointer`) and replies from strangers in the apps (looked
up and verified, never imported: a reader's published pages show only what they follow); 5
(`CacheFetcher`); 6: labelers in the apps (`App.set_labeler`; hide, warn, blur), services dropping
identities and refusing hashes a labeler marks with a drop value (`--labeler`, `--drop-label`,
default `!takedown`), and reports (`coulomb.report@1`, sent with `dm.send` to the reader's
labelers; labelers label from the apps, and withdrawing a label deletes it). The web front end's
"Everyone" and pages of people not followed come from the server's query service when it runs
one (`--trust-local` covers its own sites; only those who consented appear, and nothing is copied
whole). Lookups share a `LookupCache` in memory, with identities for an hour, heads briefly, and
nodes and records bounded. A stranger's second post costs its own object, and nothing of theirs
joins the reader's files. 7: `--search` (`coulomb/search.py`). It keeps a token index only (FTS5,
contentless), within `--search-days`, `--search-max-posts` and `--search-max-mb`, and fetches at
most `--search-fetch` records per check round. It answers at most `--search-qps` searches a second,
with pointers like every answer. Edits re-index, and deletions and withdrawn consent remove.

1. The consent field: authority validation, an app setting, and the web front end's accounts.
2. The head relay and readers' use of it (changes, wake registration, slow direct checks). This
   saves the most requests.
3. Lists, and trusted sets from explicit, hops and list sources.
4. The query service and proofs; the app uses it for replies from strangers and for
   notifications. The directory moves onto it.
5. The cache, and readers' cache locations.
6. Labels and the client's actions; caches refusing hashes; reports through the inbox.
7. Full-text search, behind a flag.

---

## C.O — Projections, chat, and public rooms

**Status: implemented** (`chat/`, `coulomb_app/web_chat.py`; tests in `tests/test_chat.py`,
`tests/test_rooms.py`, `tests/test_hosted.py`).

**Projections.** One identity can be shown in several ways. The microblog (the "Twitter-like"
one: posts, follows, the static site) and chat (the "Matrix-like" one: conversations, groups,
rooms) are separate packages over the same repository. Chat keeps no follow graph of its own:
whoever you follow may message you, and names come from profiles. `microblog.App.add(projection)`
merges what a projection needs to read into the follows' subscriptions:
- `selections(iid)` of everyone read;
- `people_to_read()`: people you don't follow (group members, people in your rooms), read
  privately for that only;
- `quiet()`: of those, people the projection reads itself, only when there's something new of
  theirs (a room's log says so), so a big room doesn't cost a request per participant per sync;
- `after_sync()` and `after_publish()`.

The web front end (`coulomb-serve --web`) mirrors this: a shell (accounts, devices, follows) with
parts chosen by `--web-apps`.

**Public rooms** are conversations anyone can read, in one agreed order, with nothing
encrypted. Each message is a public record in its author's own repository, so it is
published, verified, edited and deleted like any record:

| Record | Fields | Links |
|---|---|---|
| `chat.room@1` (the owner's) | `name`, `about`, `sequencer: {url, key}` | — |
| `chat.say@1` | `text` | `room`, optional `chat-reply` → a say |
| `chat.react@1` | `key` | `room`, `chat-react` → a say |

(Own link types, not `reply` and `react`, so microblog notifications don't pick them up.)

**The sequencer keeps the order, as pointers.** After a record is on its author's site, the
author posts `room_post {room, item, loc}`; the sequencer appends a signed, hash-chained
`room-entry` `{room, seq, item, loc, chain, at}`. Edits and deletions are pointed at again, so
readers know to read that author again. `room_read {room, after}` returns entries. Rooms are
public, so neither op is signed:
- **A pointer proves nothing.** The item's id names its owner, and readers fetch the record
  from that owner's site, verified, reading only `links "room" X`. A pointer to something
  unpublished shows nothing; it stays pending (its author is read again at each sync, for a
  day). A wrong `loc` fails the identity check; up to three sites are kept per participant.
- **Limits:** 120 pointers a minute per room, 5,000 kept per room (older ones dropped; the
  messages stay on their sites), 10,000 rooms per sequencer.
- **Readers check the chain.** A sequencer that rewrites history or shows different orders is
  caught at the first entry that doesn't follow on, and reading the log stops there.

**Joining** takes the room's address, `<owner's site>#<room id>`. Joined rooms are kept in the
personal box (private; every device knows them). The owner is read for their rooms' records;
everyone in the room's log is read for what links to the room. Order is the log's, then any
message it doesn't list (by creation time). The log is only an index: anyone who knows the
participants can read a room from their sites alone.

**Moderation is records too**, in the owner's and moderators' repositories, linked to the room,
so readers verify it like the rest:

| Record | Who counts | Effect |
|---|---|---|
| `chat.mod@1` `{location}`, link `chat-mod` → identity | the owner's only (C.SQ: the team's) | a moderator (read in full, never "quiet") |
| `chat.hide@1`, link `chat-hide` → a say | the owner's or a moderator's | not shown (moderators see it, marked) |
| `chat.ban@1`, link `chat-ban` → identity | the owner's; a moderator's, of a non-moderator | their messages and reactions aren't shown, and their site isn't read |

The owner can't be banned. Undoing is deleting the record. Moderation records are pointed at like
messages, so readers know to read the moderator again. The sequencer doesn't enforce bans (it
can't tell who the owner is); its per-room rate limit bounds what a banned person can still post
there, and readers ignore it.

**A room with no sequencer** (implemented). Someone with none among their services (a site on a
static host, C.L.8) makes a room all the same: its record has no `sequencer`, and it is read from
the sites of the people in it alone. Who is in it is records too: the owner, the moderators, and
whoever someone already in it added, `chat.member@1 {location}`, link `chat-member` → identity
(`room.members@1`: the closure from the owner and moderators, the banned and whoever only they
added left out). Readers read every one of them at each sync (there is no log to say who has
something new), and order is the messages' own times. Saying something takes being in it: anyone
can read the room, but a stranger's messages would be on a site no reader knows. Nothing here is
live; a room of a few dozen people costs each reader that many site reads a sync. Encrypted rooms
are the circles' (C.G.3), live ones MLS's (C.G.4).

**Room lists.** Creating a room points the sequencer at the room record itself, which tells it where
the owner's site is (the first three sites given are kept, so a wrong one can't hide a room).
`room_list` returns the rooms with such a pointer, most recently active first. The list is
unverified: a client reads each room's record from its owner's site (`sync.lookup`, a verified
point lookup that imports nothing) and shows only rooms whose record exists, names this
sequencer, and isn't `listed: false`. Checked names are kept for an hour.

**Not yet:** per-room unread counts, and wake-ups from a room's sequencer (`room_watch` exists;
devices don't register yet).

**Changing (C.G):** rooms live in a scope, public or private, inside circles as outside them, and
the sequencer's room log becomes part of the log service (C.G.5), which knows a circle's roster
and can enforce bans.

---

## C.V — Replies, reactions, edits and deletions

**Status: implemented.** Public posts and messages use one vocabulary, carried in two ways.
(Circle chats and rooms still differ; C.G.3 moves them to one vocabulary.)

**Public posts** are records in the repository:
- **Reply:** a post with `reply` and `root` links (unchanged).
- **Reaction:** `coulomb.microblog.react@1 {"links": [["react", post]], "key": emoji}`.
  - There is one per account, post and emoji; undo deletes it.
  - Likes stay as they are; a like is the default reaction.
  - `react` joins the relations a reader subscribes to about itself, so reactions notify.
- **Edit:** the core `edit` op on the post. Links to the parent, root and quote are kept, as are
  embeds; tags and mentions are recomputed. Readers see "edited", since the entry's modified
  time differs from its created time.
- **Delete:** the core `delete`, an authenticated tombstone.

**Messages** (inner records, one-to-one and in groups):
- **A message's reference** is `ref = message_id(sender identity, nonce)`.
  - It's the same on every device, whichever way the message came: published, by inbox, or as
    the sender's own copy.
  - The nonce is bound into the record's AEAD, so nobody can attach a ref to another sender's
    message.
- **Reply:** the message carries `"reply": ref`.
- **`coulomb.msg-react@1 {"to": ref, "key", "on"}`:** the latest one per identity, ref and key
  counts, ordered by (time, id).
- **`coulomb.msg-edit@1 {"to": ref, "set": {fields}}`:**
  - It counts only from the target's sender identity (any of its devices).
  - Later edits win field by field; `type` can't change.
- **`coulomb.msg-delete@1 {"to": ref}`:**
  - It counts only from the sender.
  - Devices that receive it drop the stored content and its edits, and show "deleted", also
    when the deletion arrives before the message.
  - Clients honour it, but it can't be forced: a recipient may have kept a copy. Inbox unsend
    (C.B.9) is the enforced form, before delivery.
- **Read state** is a mark per conversation on the device, which gives unread counts.
  - It isn't shared with others: on the static tier each read receipt would be a published
    record. Receipts come with C.L's layers 1 and 3.
  - It isn't shared across one's own devices yet either.
- **Folding is in the core:** `Messenger.messages(conv)` applies the control records; the app
  picks the fields it shows.

---

## One-paragraph reference description

Coulomb is a decentralized, static-hostable, authenticated synchronization and derivation substrate. A stable identity directly authenticates its current authority against immutable genesis, and independently authorized devices publish signed append-only commits carrying create/edit/delete operations over owner-scoped entity IDs. An authorized checkpoint publisher signs the roots of content-defined authenticated trees (the current archive and generic indexes) together with the exact writer frontier they cover, enabling verifiable, complete range queries and selective synchronization without traversing historical commits. Each repository explicitly chooses external sources and preserves their origin proofs without recursive fetching. Stable IDs can resolve to authenticated tombstones after owners erase content, changing the archive root without requiring permanent payload retention. A single incremental build engine derives trees, packs, feeds, and static pages, invalidating only affected results and preserving strict no-op behavior for unchanged outputs.

---

## C.E — Storage efficiency (v6)

Measured on a microblog site with short posts (83 B of text on average), published every 10 posts. The figures are protocol files only, excluding rendered HTML.

| | before | v6 (4,000 posts) |
|---|---|---|
| bytes per post | ≈1,700 (20× the text) | **541 (6.6×)** |
| files per post | 3.3 | **0.15** |

What changed, roughly in order of payoff:
1. **History stored once.** Sealed commits and their records exist only in packs (§II.11). Before, every one was both a loose file and a pack item.
2. **Compressed packs.** zlib over a whole pack: commits shrink to ≈45%, records to ≈30%.
3. **One commit per publish round** (the open commit, §II.6). The signature and `prev` are shared by every write in a round.
4. **Front-coded tree nodes** (§II.7). They drop the repeated type, time and owner prefixes.
5. **Old checkpoints removed** once their nodes leave retention.

Where the 541 B go now:
- current tree nodes: ≈220 B (two core indexes per post; each entry carries the entity's archive entry, with a 32-byte op digest);
- the cold-start node snapshot and delta packs: ≈180 B;
- commits: ≈47 B;
- records: ≈47 B (text included);
- the unsealed tail and retained nodes: the rest.

Further levers, not taken yet:
- Leave the op digest out of `time`/`links` values (≈60 B per post). Readers would then look up the archive entry for it.
- Drop the node snapshot (≈150 B per post), at the cost of cold starts fetching nodes one by one.

The device folder is separate: the derivation engine's memo tables still dominate it (≈34 KB per post).


## C.C — Circles: sealed audiences without a live service (implemented)

**Status:** implemented (2026-12): the core in `coulomb/circle.py` (`repo.circles`, a projection of
every `microblog.App`); posts to circles in `microblog/circles.py`; group chats on circles in
`chat/circles.py` (a new group is one when no sequencer is listed); the web and app UIs. Tests in
`tests/test_circle.py` and `tests/test_circle_posts.py`.

**What it is for.** A family, a club or a team wants posts, photos and conversations that only its
members can read, while everyone still publishes from their own site and no live service is
needed. A **circle** is a named audience with members and admins. Anything a projection writes can be
sealed to a circle instead of being public: a post, a reply, a reaction, an edit, a chat message.
Outsiders see ciphertext under tags that look random. They can't tell what it is or who else is in
the circle.

**Requirements (decided).**
- Works on static hosting alone (C.L.0). A live service may later add speed, never safety.
- Two roles: **admins** add and remove people, promote and demote admins; **members** read, write
  and leave.
- The member list is visible to members only. (C.G relaxes this: content stays sealed, while the
  roster may be known to the circle's log service and a member's hosted server.)
- A newcomer may read the circle's history: configurable per add, on by default.
- At most 500 members.
- In the core, so microblog, chat and later projections share one mechanism.

### C.C.1 Why not static groups' encryption

A static-tier group message (C.B.7) carries one Double Ratchet slot per device of every member:
cost members × devices per message, a session between every pair of devices, a cap of 32 slots.
That buys forward secrecy per message and healing after a compromise, and it doesn't scale.

A circle pays per **membership change**, not per message:

| | static groups (C.B.7) | circles |
|---|---|---|
| A message or post | one slot per member device (≤ 32) | one AEAD, whatever the size |
| A membership change | an announcement to each member | one key wrap per member identity (~1.1 KB, X-Wing) |
| Sessions needed | between every pair of devices | none: wraps go to box keys (C.B.2) |
| Forward secrecy | per message | per key epoch |
| Healing after a compromise | automatic (DH ratchet) | at the next new key (removal, device revocation, rotation) |
| Slot count visible to observers | yes | no slots |

Authorship isn't weakened: every record is in its author's own repository under their commit
signatures, so a member can seal under the shared key but can't write as someone else.

**The trade, stated.** Whoever holds an epoch key reads everything sealed under it. A device stolen
mid-epoch reads that epoch's archive (which is published, so it stays readable), and the thief keeps
reading until the next new key. The race people first think of (an admin removes B while C posts
before C has seen the removal, so B reads C's post) is the same in both schemes: without a single
agreed order, a sender seals to the membership it knows. It ends at C's next sync.

### C.C.2 Keys and epochs

- **Epoch key** `k_e`: 32 random bytes, new at every step of the roster chain (C.C.3).
- **A record's content key** `K = HKDF(k_e, "coulomb-circle-key/v1" || nonce)`. The record is a
  `coulomb.sealed@1` (C.B.3) with `"seal": {"circle": key_id}` in place of ratchet slots, where
  `key_id = HKDF(k_e, "coulomb-circle-kid/v1")[:4]` says which epoch key opens it. Its AAD binds the
  author, nonce and tag, as for every sealed record. Images are sealed blobs (C.B.3), as in messages.
- **Tags, one per author, changing with membership:** `tag(author) = HKDF(tb, "coulomb-circle-tag/v1"
  || author_iid)[:16]`, where the **tag base** `tb` is the epoch key of the last step that changed the
  roster (scheduled key changes keep it). One shared tag per circle would let anyone scanning sites
  see which identities post under the same tag, and so learn the membership; per-author tags differ
  for every author. A reader selects one tag per member per membership epoch: a daily key would
  otherwise cost one selection per member per day of history. Removal changes the tags, so removed
  members can't even find new records.
- **Records under a replaced key** are read only if created up to a day after the step that replaced
  it, so a removed member can't keep writing under the old key.
- **Where keys live:** in `private/circles.sealed` on each box-trusted device (C.K.4), rebuilt from
  welcomes and steps, which are sealed to the box key, so every device of a member has them and the
  box backup covers them. Old epoch keys are kept while history is wanted.

### C.C.3 The roster chain

Every change is a **step**: a record in its author's repository, under that author's **control tag**
for the previous epoch (`HKDF(k_{e-1}, "coulomb-circle-control/v1" || author_iid)[:16]`), so members
find it by selections like any sealed record.

```text
step = {"circle": id, "e": n, "prev": H(step n-1), "at",
        "change": bool, "removes": [iid],    # readable by the previous epoch's members
        "roster": AEAD(k_n, {"name", "members": [{iid, locations, admin, box key n}]}),
        "wraps": [HPKE(box_pub(member), k_n, info = id || prev || n)], "parts": count}
        # recipients unnamed, padded to the next of 8, 32, 128, 512; beyond 160 wraps the rest go
        # in `coulomb.circle-wraps@1` parts under the same tag (a record stays within its size limit)
```

- **Valid** if `prev` is the step a member holds, its author was in the previous roster, and:
  - a step that changes the roster (add, remove, promote, demote) is by an admin of the previous roster;
  - a step that only rotates the key may be by any member (C.C.4).
- **The first epoch** has no step: its head is `HKDF(k_0, "coulomb-circle-genesis/v1" || id)`, and the
  creator welcomes themself (so their other devices join).
- **Newcomers** get a welcome, HPKE-sealed to their box key under the pair tag (C.B.4) between the
  admin and them: the circle id, the current step's location, `k_n`, and the earlier epoch keys
  when history is on for that add.
- **Members find their wrap** by trial decryption: one X-Wing decapsulation per wrap (≈0.3 ms here),
  so ≈150 ms for a 512-wrap step.
  A member who finds none was removed. (C.G.4 names wraps by recipient instead, with no padding.)

**Concurrent steps, with no sequencer.** Two valid steps on the same `prev` fork the chain. Every
member applies the same rule, so everyone converges once they've read both:
1. a step that changes the roster beats one that only rotates the key (members can't undo a removal);
2. a step that removes the other step's author beats it;
3. otherwise the lower hash wins.

The losing step's author applies the winner and redoes their change on top. **Limit, stated:** admins
are trusted with each other. An admin who's being removed can contest it with a step of their own, and
no rule made only of signed records can stop that. Pick admins accordingly. A log service, if the
circle lists one, makes the order authoritative (C.G.5).

### C.C.4 Membership operations

| Operation | Who | New key | Cost |
|---|---|---|---|
| create | anyone | yes | one step, one wrap |
| add (history on or off) | admin | yes | one step, a wrap per member, a welcome |
| remove | admin | yes | one step, a wrap per remaining member |
| promote, demote | admin | yes | one step |
| leave | member | none (they publish `leave`) | the next admin to see it removes them |
| rotate | any member | yes | one step |

- **Device revocation** rotates the member's box key (C.R). Their devices then rotate the circle key
  on their own, so the revoked device stops reading.
- **Scheduled key changes** (the roster's `rotate`, in ms; set by an admin; by default weekly for a
  circle of posts and daily for a chat) bound how long a stolen key reads new records. When the key is
  due, members take turns: each waits `period × (its place / members) / 2` longer, its place in an
  order derived from the epoch key, so usually one member changes it and a race is settled as any fork.
  C.G.4 turns scheduled changes off by default.
- **A member left out of a rotation's wraps** (a member can't be checked to have wrapped to everyone)
  is shown the circle as locked rather than treated as removed. Members are trusted not to do this.
- **Batches:** several adds or removes go in one step.
- **A 500-member step** is about 560 KB of wraps. That's fine for occasional changes. Beyond 500, a
  tree scheme (TreeKEM-like, about log n wraps per change) would be the next step; it's out of scope.

### C.C.5 Reading

- Members sync each member's content tag for every epoch key they hold, and control tags for the
  head and the last few epochs (a competing step seen late can still win), through `Selection`s, as
  for DMs and groups. Locations come from the roster, so members needn't follow each other.
- **Cost** is like following everyone in the circle: one head check per member per round (head-only
  checks apply). Asking a public head relay (C.A) for exactly a circle's members would tell it who's
  in the circle, so readers that use one mix those heads in with their follows. (C.G.5 drops
  this: a hosted member's server already reads the circle's tags.)
- **Opened records** go into a device-local private index (C.B.10's private rules), never into
  `links` or any public view.

### C.C.6 What projections get

```python
repo.circles.create(name) -> cid
repo.circles.add(cid, [iids], admin=False, history=True)
repo.circles.remove(cid, [iids]); .set_admin(cid, iid, on); .leave(cid); .rotate(cid)
repo.circles.roster(cid) -> {"name", "members": [...], "admins": [...], "me_admin": bool}
repo.circles.seal(cid, inner) -> entity id      # a record of mine, sealed to the circle
repo.circles.records(cid, type=None)            # opened, verified records of every member
repo.circles.edit(cid, eid, inner); .find(eid) -> (cid, record); .list(); .forget(cid)
repo.circles.selections(iid)                    # what sync reads, per member
repo.circles.refresh()                          # welcomes, steps, leaves (after every sync)
```

Edits and deletes are ordinary entity edits and deletes of the sealed record. An edit re-seals under
the current epoch; a delete erases the ciphertext and its sealed blobs.

- **Microblog:** an audience on a post, either public or a circle. Replies, reactions and quotes of a
  circle post stay in its circle, and it can't be reposted publicly. A circle of posts is a **space**
  in the apps, with its own feed, its own chat (chat records sealed to the same circle) and its
  members; Home stays public, so it's always clear what's inside a circle and what isn't.
- **Chat:** a group chat over a circle (a new group's kind when no sequencer is listed; every member
  is an admin, as in other groups). Messages cost one AEAD, groups reach 500, no per-device sessions
  are needed, and slot counts no longer show. Reactions are records of their own; read marks are the
  device's. It gives up per-message forward
  secrecy and automatic healing, the trade in C.C.1. Conversations between two people stay on the
  Double Ratchet. MLS groups remain the choice when a sequencer is available. Under C.G a
  group is always a circle, its chat is its default room, and MLS is one of its key schedules.

### C.C.7 What observers see

- Sealed records and blobs, their size buckets and times, per-author tags that change with membership.
- That an identity has circle activity at all, but not with whom, how many, or what.
- Wrap counts padded to steps: a circle's size is known only to within a bucket.
- A host that gates reads to members' devices (a later option for one's own server) would hide even
  that.


## C.G — Groups as circles: scopes, rooms and key schedules (decided; steps 1–4, 6 and part of 7 built)

**Status:** decided (2026-12-14), partly built (C.G.9). Where this section and an earlier one differ, this
section is the plan and the earlier one says what the code does today. The order of work is C.G.9.

**Why.** "A few people talking in one place" is built five times today, each with its own keys,
order, delivery and record types: one-to-one messages and static groups (C.B.7), MLS groups
(C.B.9), circle chats (C.C) and public rooms (C.O). Three message vocabularies and three copies of
chat's rules (`chat.*`, `circle.*`, `room.*`, C.X.5) follow from that. A server setting picks the
crypto (`Chat.group_kind`: MLS when the creator lists a sequencer, else a circle), so the same
button gives different guarantees and features. And much of circles' cost goes to hiding their
shape (per-author tags, unnamed padded wraps, mixed head checks) from servers that already see it:
a hosted member's server syncs the circle's tags for its browser device (C.L.7).

**The rule this section follows:** a circle's *content* is sealed from every server; its *shape*
(who is in it, when they post) may be known to the services the circle uses, so they can order,
relay and wake.

**Pull-only always works.** Every circle works with static hosting alone and no live server:
members' records sit on their authors' sites, and readers pull them (level 0, C.G.7). A live
service such as the log service (C.G.5) only adds to that, with wake-ups, faster delivery, enforced
bans and ordered roster steps. Losing one costs speed, never records or access. The only features
that need one are those that can't exist without it (the MLS key schedule, C.G.4), and a circle
opts into them.

### C.G.1 Scopes

A **scope** is where a projection's records live and who can read them. Every projection writes the
same records whatever the scope; only the envelope differs.
- **Public scope:** the record as published today, links and all.
- **Circle scope:** the same record as the inner of a `coulomb.sealed@1` (C.B.3) with
  `"seal": {"circle": key_id}`. **Links go inside the seal.** The core's refusal of sealed records
  with `links` stays for the clear envelope; the opener (C.X.6 step 4) indexes opened items' links
  into a private links map shaped like the public one.
- **One rule set.** Projection rules take a scoped source that yields public entities or opened
  items through one accessor. Rooms' rules then serve public and circle rooms, and the microblog's
  post rules serve public feeds and spaces; the `circle.*` and `mb.c*` copies go.
- **The core's circle maps.** `coulomb.scope` indexes opened items into private maps shaped like the
  public ones: records by type and time (`scope.time`, and per circle `scope.time.by`), links
  (`scope.links`, by relation and target), and the keys of sealed blobs in embeds (`scope.blobs`).
  Any projection registers them in its sealed engine and reads them through `Scoped`, so circle
  support costs a projection no indexes of its own. The static site's rules stay public-only on
  purpose: they render pages for anyone to read.

### C.G.2 Circles are core; projections work in any scope

**A circle is a core feature, not an app's.** It is a roster with keys (C.C, C.G.4) and a scope
(C.G.1). Every projection, whether it is the microblog, chat, a photo feed or one not written yet
(for example a location-based one, C.G.10), works the same way **globally (the public scope) or within any circle
its user is in**. It writes the same records either way and reads them through the same maps (the
core's public `time` and `links`, or the circle scope's private ones). No projection needs keys,
indexes or record types of its own to support circles.

**Groups are built on circles.** Every group that a user can make (a space on the Circles page, a
group chat, a private room) is a circle underneath, with the same roster, keys, sealing and
moderation. What used to be the group kind is the circle's **key schedule** (C.G.4), chosen by the
creator and never inferred from which services are listed.

**Where a circle shows is separate from what it holds.** The user-visible concepts stay distinct.
**Circles** (closed groups of people, shown as spaces on the Circles page) are not the same thing
in the UI as **group messages** (shown in Messages). A circle's `kind` records only which of these
an app lists it as:
- `posts`: a space on the Circles page, with its feed and its chat;
- `chat`: a group chat in Messages;
- `room`: a private room, listed inside its parent circle's chat.

`kind` never limits what a circle holds. A group chat can carry posts or photos, and a space has a
chat, because every projection reads every circle its user is in. An app decides what it lists and
where.

### C.G.3 Rooms

`chat.room@1` is a record in a scope, and a room is **public or private, inside a circle as outside
one**:
- A **public room** lives in the enclosing scope. Outside a circle that is today's public room
  (C.O). Inside a circle, its record and messages are sealed to the circle, so every member sees it
  and nobody else does.
- A **private room** is sealed to a circle of its own, record and messages both, so non-members
  don't see that it exists. Inside a circle that is a **sub-circle** whose roster must stay within the
  parent's (an "admins" or "planning" room). Sealing to the narrower key is the access control, so
  nothing is sealed twice.
- A circle can hold any number of rooms. **A circle's chat is its default room**, and a space's feed
  is the microblog's posts in the circle's scope.
- **One vocabulary everywhere:** `chat.say@1` and `chat.react@1` with `room` and `chat-reply` links;
  edits are entity edits; deletes are tombstones. Moderation (`chat.mod@1`, `chat.hide@1`,
  `chat.ban@1`) works the same in every scope. Circle chats' `microblog.message@1` and
  `chat.reaction@1` move to it once.

### C.G.4 Key schedules

The key schedule sets a circle's security and cost; nothing above it changes. The API takes it when
a circle is made (a dropdown in the UIs); changing it later is a roster step that starts the new keys,
and older records stay under the old ones.

| Key schedule | Live service needed | Newcomers see history | Forward secrecy | Cost |
|---|---|---|---|---|
| **Epoch key** (default) | none | yes, by default | per epoch, and only if old keys are forgotten | one wrap per member at each roster or box change |
| **MLS** | a log service (C.G.5) to order commits | no, only from when they join | per message, with healing after a device is compromised | a commit per roster or device change, plus regular updates for healing; a private room needs its own MLS group |
| **Pairwise** (C.B.7's static groups) | none | no | per message, through a ratchet per device | a ratchet slot per device; at most 32 devices |

- **Epoch key** is C.C's scheme with three changes:
  - wraps are named by recipient (the box key id), so there is no padding and no trial decryption.
    A step is already sealed under the previous key, so only previous members see the names; a
    removed member learns who stayed;
  - scheduled rotation is off by default. Keys change at roster changes and box rotations (C.R).
    While old keys are kept, a scheduled change protects only against an epoch key leaking without
    its device, and it costs a full step (about 560 KB at 500 members) and shrinks the history a
    newcomer's welcome can carry (`_welcome` keeps at most `INNER_MAX / 2` of old keys: about a
    week at 500 members with daily changes);
  - optionally, a circle **forgets keys after N days**: real per-epoch forward secrecy, with
    newcomers' history only within the window.
- **MLS:** each sealed record's body is an MLS application message (`mls.encrypt`, per-sender
  chains) instead of an AEAD under the epoch key; the envelope, tags and links are as for any
  sealed record. MLS leaves are devices while the roster names people, so members' devices join by
  key packages and the log service orders roster steps and commits together. It is offered only
  where the circle lists a log service.
- **Pairwise** keeps C.B.7's static groups as the group that needs no live server and keeps
  per-message forward secrecy. Its inner records are the circle's ordinary records. The web UI
  needn't offer it; the API and the command line do (the CLI has no group commands yet).

### C.G.5 What a live service may know: a log service

A circle may register with a **log service**, the sequencer's two halves (room logs, C.O; MLS
relay, C.B.9) merged into one API: `append(scope, entry)`, `read(scope, after)`, `watch(scope,
token)`.
- It **knows the roster:** identities and wake tokens. That gives circles wake-ups across servers
  for new circle content (a wake-up says only that something new is there; members still fetch and
  open the records from their authors' sites, as in pull-only mode),
  and lets it enforce bans, which C.O's sequencer can't ("it can't tell who the owner is").
- It **accepts appends** signed with the epoch's posting key, as MLS relay posts are today, so
  removed members can't post.
- It **holds** pointers (as room logs do), relayed sealed records (7 days, as the MLS relay), roster
  steps and MLS handshakes. **It never holds a content key**; C.B's rule stands: a broken or lying
  log can delay or withhold, never read or forge.
- **With a log, roster steps are ordered there,** which ends C.C.3's stated hole (an admin
  contesting their own removal). Circles with no log keep C.C.3's fork rules.
- Readers no longer mix circle heads into head-relay queries (C.C.5): the shape is not secret.

### C.G.6 One-to-one messages

Conversations between two people stay on the Double Ratchet (C.B.7), where per-message forward
secrecy is real and cheap. Their inner records take `chat.say@1`'s fields; the ref-based controls
(C.V) stay, because inbox-delivered messages have no entity id.

### C.G.7 Levels

| Level | Circles with no live service | What a log service adds |
|---|---|---|
| 0. Static | records on authors' sites under per-author tags; readers scan members' sites; fork rules for steps; public rooms readable from sites alone; pairwise circles need nothing live | nothing needed |
| 1. Wake-ups | none across servers | the log wakes the roster on each append |
| 2. Guarantees | content sealed to the scope; authorship from commit signatures | one order for roster steps; posting only with the current epoch's key; bans enforced; the MLS key schedule |
| 3. Fast transfer | publish latency | sealed records relayed for 7 days, one fetch per scope instead of one per member |

### C.G.8 What changes elsewhere

- `Chat.group_kind` and `Messenger.new_group`'s choice by sequencer go; the creator picks the key
  schedule.
- C.B.7's "sender keys" were never built; groups use pairwise slots. C.B.9's table says groups
  without a sequencer use sender keys; they use circles today, and under this section the circle's
  key schedule.
- C.C's requirement that the member list is visible to members only becomes: content is visible to
  members only; the roster may be known to the circle's log service and to a member's hosted
  server (C.L.7).
- C.C.1 and C.C.4 describe per-epoch forward secrecy; with keys never deleted and history on, it
  holds only with C.G.4's forgetting.
- C.X.5's circle and room maps fold into one set over a scoped source.
- C.C.6's "posts to circles" and circle chats stop being per-app circle features: circles are core,
  and any projection works in any circle (C.G.2).

### C.G.9 Order of work

1. Links inside sealed records, and a private links index over opened items.
2. Circle chats on the room vocabulary; a circle's chat becomes its default room; many rooms per
   circle; public and private rooms.
3. One rule set over a scoped source; delete the `circle.*` and `mb.c*` copies.
4. Epoch-key changes: wraps named by recipient, scheduled rotation off by default, optional
   forgetting.
5. The log service: the sequencer's room and relay ops merged, with roster, wake-ups and bans;
   roster steps ordered there when present.
6. Private rooms (sub-circles) inside circles.
7. The key schedule as a circle setting (epoch key, MLS, pairwise), in the API and the CLI; MLS
   groups and static groups become circles with those schedules.

Built so far:
- **1.** `Circles.seal` takes links inside the inner record (checked as public links are); members
  index them in their private engines (the rooms' maps below). The clear envelope still refuses them.
- **2, 3 (chat), 6.** `chat.rooms.rules` takes a scope: `Public` (entities linked to rooms I'm in,
  maps `room.*`) or `chat.circles.Sealed` (opened circle records, maps `circle.room.*`). Circle chats
  write `chat.say@1`, `chat.react@1`, `chat.room@1`, `chat.hide@1`, `chat.ban@1` and `chat.mod@1`
  sealed to the circle; records from before (`microblog.message@1`, `chat.reaction@1`) read as the
  default room's. A circle's admins (from the items' `circle.admins`, kept by `Circles.opened`) and
  a room's creator moderate. A circle's default room's id is the circle's; a named room's is its
  `chat.room@1` record's (group id `circle-<circle>.<room>`). A private room is a circle with
  `"parent"` in its roster, its members the parent's. The `circle.msg`, `circle.react` and
  `circle.unread` maps are gone.
- **4.** Wraps are `[enc, ct, iid, box key n]`, unpadded and unshuffled; steps from before still
  open by trial. `ROTATE` is empty (keys change with the roster and box keys unless a circle sets a
  period). `forget` in the roster (`create(forget=)`, `set_forget`): members drop keys replaced
  longer ago than it (plus `LATE_MS`), keeping the last `WATCH` epochs for forks, and the records
  under them with them.
- **7 (in part).** `Chat.create_group(name, iids, schedule)` and the app's `create_group` take
  `"epoch"` (the default, a circle), `"mls"` (only with a sequencer among one's services) or
  `"pairwise"` (a static group); `schedules()` lists what's offered, and groups report their
  `"schedule"`. A group no longer becomes MLS just because a sequencer is listed. The web's new
  group page offers MLS where it can; the command line reaches all three through `call`.
  `group_rooms`, `create_group_room` and `moderate_group_room` are in the app's API.

- **3 (posts), C.G.2.** `coulomb.scope` holds the circle scope's private maps (C.G.1). The
  microblog's replies, reactions and sealed images in circles come from them; `mb.creply`,
  `mb.creact` and `mb.cblob` are gone, and only `mb.cpost` (which posts are top-level) is the
  microblog's own. Circle posts carry tags like public ones. Posts and chat both read every circle
  one is in, whatever its `kind`; `kind` only picks where the app lists it (`profile.circles()` lists
  spaces, `CircleChats.joined()` lists group chats and private rooms).

- **5 (2026-12-27).** The log service is the sequencer (`services.LogService`, a server's
  `sequencer` role): `log_open`, `log_append` (with `after`: ordered, a roster step, `next` the
  next epoch's posting key; without: relayed a week), `log_read` (both, after a seq and a cursor)
  and `log_watch`, over the same keys as MLS groups' ops, which stay. A circle names its log in its
  roster (`Circles.set_log`, an admin's roster change; the app's `circle_log` with the log its
  identity lists; Settings on the circle's members page). It posts with a key every holder of the
  epoch key derives (`circle.post_key`), so a step that removes someone stops their posts there.
  Each step goes to the log as soon as its author's device reaches it, after the head that
  device read; with a log, `pick` takes the step the log ordered first, and the fork rules only
  for steps it never ordered. A record sealed to the circle is announced (author, id) after it's
  published; members read who posted (`Circles.due`) and register their wake token, and the log
  wakes them on each append. Entries are checked as the sequencer's (signed, chained). A
  device that can't reach the log keeps what waits for it (at most 200) and reads everything
  from the sites as before: the log adds speed and one order, never records or access.

Not built yet: relayed sealed records read in place of the sites (C.G.7 level 3); readers
leaving circle heads out of head-relay queries (C.C.5) once circles have logs; MLS and static groups as circles (records sealed by
`mls.encrypt` or pairwise slots inside a circle's envelope, one roster). The web chat has a
circle's rooms as tabs above its chat, and makes new ones, private or not (`web_chat`'s
`new-room` page).

### C.G.10 Open

- The default key schedule on a server with a log service. Proposed: the epoch key (newcomers get
  history), with MLS one setting away.
- ~~Whether to build "forget keys after N days" with step 4 or later.~~ Built with step 4.
- **Future projections to leave room for (not planned to build).** A location-based projection
  ("nearby": who in a circle, or anywhere, is close by for a while) is a possible future separate
  projection. Nothing in C.G does anything with location. What the design keeps possible for it:
  records that are short-lived and never written to anyone's site, sealed to a circle like any
  other record, and delivered through an optional live service. The scope maps (C.G.1) and the log
  service's `append`/`watch` (C.G.5) take any record type, so such a projection would need no
  change to circles.

---

## C.M — Moderation: what a server carries (implemented)

**Status:** implemented (2026-12): `coulomb/moderation.py` (decisions, staff, reports, notices,
kept copies, the log); enforcement in the host, the sequencer, the aggregator and the web front end
(`coulomb_app/web_admin.py`); `coulomb-serve mod`. Tests in `tests/test_moderation.py`. The legal
processes that use these tools (notice forms per law, deadlines, reporting to authorities) are for
a server's operator to set up; the tools are meant to be enough for them.

**Principle.** Everything in a repository is signed by its owner's devices, and a server never
uses an account's keys to moderate it (a hosted web account's keys are unlocked on the server while
it's signed in; moderation doesn't touch them). What a server decides is what *its* roles carry.
Its decisions are records of its own, not labels in anyone's repository.

**Decisions** are by subject:
- *object* (a post, a room message, an image), *withhold*. The host works out which files of the
  owner's site carry it: its record, packs holding it (opened, item ids compared), and published
  pages naming its digest. The record's embeds (images) are withheld with it. Those paths answer
  451; the site's markers screen each later write, so a page published again with it in is
  withheld too. Nothing is deleted: with sites in a bucket, a withheld file is taken out of the
  bucket and kept on the host, and put back if the decision is lifted. Older records live only
  in packs, so a withheld pack gets a stand-in, the same items less what's withheld under a
  digest of its own, and the catalog readers get names the stand-in in its place (the store
  keeps the catalog the site wrote). Withholding never breaks a reader's sync of everything else.
- *hash* (sha256 of a file), *withhold*: every identical copy on any site. Files are indexed
  by hash as they're written (`modhash`), so this is one lookup, not a scan.
- *room*, *withhold*: not listed, read or posted to on this sequencer; hidden in the web app.
- *identity*, *suspend* (its site isn't served or written, its account can't sign in, open
  sessions end and say why) or *block* (someone elsewhere: not aggregated, cached or shown).

The aggregator treats withheld objects like a `!takedown` label and suspended or blocked identities
like a block; a decision brings its next refresh forward. The web front end filters what every
account is shown: cards, threads, the directory's and the aggregator's lookups, media, person
pages, rooms and the chat list's previews. Authors are still shown their own withheld posts and room
messages, and owners their own withheld rooms, each marked with the decision's reason and a link to
their notices (a withheld room has no message box). Everyone else isn't shown them at all: a reply
quoting one shows "a message not here", the same as a message that's missing.

**Preservation.** A decision may keep sealed copies of what it withholds, under a key derived from
the server's, until `keep_days` pass (the store's TTL drops them). Only owners and admins open
them, and each look is logged.

**Due process.** Every decision has a reason, and its author sees it (`/app/notices`, with a
banner until seen). They can appeal from there; an appeal is a report of kind "appeal" naming the
decision. A suspended account is shown the reason and the decision's id at sign-in, and can appeal
through the public form. Lifting a decision takes a reason, which the author also sees.

**Reports** come from signed-in accounts (Report on a post: to this server, and to the account's
own labelers if it has any) or from anyone through `/app/reports/new`. That form takes a link, a
kind, what's wrong and an optional contact, and is rate limited when there's no account. Kinds are
configurable, each with an optional deadline in hours. The queue shows due reports first, and a
decision made from a report resolves it.

A report without an account carries its *source*: an HMAC, under a key derived from the server's,
of the client's address (IPv4, or an IPv6 /64, since one host often holds a whole /64). The
address itself is never stored. The address comes from the connection, or from the last
`X-Forwarded-For` hop behind a proxy the operator trusts (`--trust-proxy`; on Lambda, the API
gateway's `sourceIp`). A client can't supply it: the handler drops any such header it sends. Each
source is limited per hour on its own, under the overall limit. Staff can delete all of a source's
open reports at once, and block it from reporting for a time (30 days by default, since addresses
change hands; the block lapses by TTL). Both are logged, with the count deleted.

**The log.** Every grant, revoke, decision, lift, dismissal and look at kept copies is an entry
signed by the server key (domain `moderation-log`). Each entry is chained to the hash of the one
before, and claimed with an atomic add so concurrent processes can't fork it. `verify_log` checks
the signatures and the chain from the first entry.

**The head, published** (2026-12-27). Beside the chain, the log keeps an accumulator: `acc` after
entry *n* is `sha256("coulomb-moderation-acc\0" ‖ acc(n−1) ‖ sha256(entry n))`, from 32 zero bytes.
The host answers anyone, unsigned requests: `log_head` gives `{seq, acc, at}` signed by the server
key (domain `moderation-head`, the hybrid: it's kept as evidence), and `log_hashes {after}` the
entries' hashes after a seq (1,000 at most), which show nothing of what the entries say. Whoever
kept an earlier head checks a later one extends it by folding in the hashes between
(`moderation.check_head`); a log changed before the kept head can't, even signed and chained
anew, and the two signed heads are the proof. `coulomb-serve check-log URL FILE` does it for
another server, keeping the head in FILE between runs (run it from cron); `coulomb-serve mod head`
prints this server's, to post elsewhere. A log from before has its accumulator counted from its
entries the first time. What it doesn't do: show a log isn't forked per asker (two askers would
have to compare heads), or that entries weren't left out at the time.

**Staff.** Owners come from configuration (`--owner`). Admins appoint and remove staff and open
kept copies; moderators handle reports and decide. The operator's command line acts as nobody,
and its entries say "operator".

**Not done yet:** publishing the entries themselves or transparency reports; a hash list from outside (e.g.
industry hash-matching); reporting to an authority from the queue; per-kind intake forms with
legally required fields; blocking a sender at the inbox (an inbox can't tell who sent a sealed
item: tokens and per-recipient limits are its levers); moderation inside circles (sealed: the
server can't see it, so it acts on reports with the content attached by the reporter).


---

## C.X — Apps as build rules

**Status: done** (C.X.6), but for what C.X.7 leaves open.

**The thesis.** The core gives the bare primitives: storage, federation (sync, delivery,
subscriptions) and encryption. An app is declarations plus build rules over them, in the same
universe as a Makefile: it says what each built item depends on and how it's built, and the
engine rebuilds exactly what a change touches (§9). Microblog already works this way: its site
is ~30 view rules over the core's indexes. Chat didn't: its history, folding, pages, unread
counts, conversation list and search index were hand-written incremental code, and about
2,500 lines of messaging semantics lived in the core (`dm.py`, `dmlog.py`). This section
removes that difference.

### C.X.1 What a built item is

Everything an app shows is built from sources by rules, and every rule is pure: it reads only
through its context, which records each read as a dependency (§II.12).

| Built item | Rule | Lives | Read by |
|---|---|---|---|
| A **value** | view rule `fn(ctx, key) -> value` | a memo | other rules (`ctx.get`), app code (`engine.get`) |
| An **index**: entries in a named, ordered map | index rule `fn(ctx, dkey) -> [(key, value)]`, one call per domain key | the engine's maps | rules (`ctx.scan`, `ctx.count`), queries (`engine.scan`) |
| A **file** | view rule listed by a manifest | the publication target | readers of the site |

An index is just another built item. The engine materializes an index rule's entries into its
map, as it materializes a manifest's files into the target. When a domain key's entries change,
only that key's rows change, and the change feeds invalidation like a change in the core's own
maps. Index rules can read other indexes, so derived indexes chain: messages, then a conversation
list built from them.

**Domains** say which keys an index rule is built for:

| Domain | Keys | Typical use |
|---|---|---|
| `items(app)` | each private item of that app | one message's entries |
| `entities(map, prefix)` | each public entity with a key in that range of a core map | a room's messages |
| `groups(map, of)` | each distinct group of another index's entries (`of(value)`) | one row per conversation |

A domain key whose entries are all gone, and whose source is gone, drops its memo. The rest
stay, even when they emit nothing, so a later change to what they read still reaches them.

**Queries** are reads of built maps at request time: a page of a conversation is one range read
of already-built entries. A query records nothing and costs what it returns. That's the
division: rules decide what's built, queries only read what was.

**Storage policy** belongs to the device, not to rules: an index can be bounded by time or size
(`engine.drop_older`, `engine.touch`), which deletes or rebuilds entries in batches without
recomputing the rest.

### C.X.2 Sources

| Source | What | Dependency |
|---|---|---|
| The public store | verified entities and the core's maps (`time`, `links`, …) | entity, range |
| Identities | an identity's current authority (devices, locations) | identity |
| **Private items** (`coulomb/items.py`) | opened records the device holds sealed: messages, circle posts | item, scan |
| Config | the store's (public engine) or the items store's (private engine) | config |
| Built maps | indexes this engine built | scan |

**Private items** are the core's output of encryption: whatever the core opens (a pairwise or
group message, a circle post) becomes an item, `{"id", "app", "thread", "from", "at", "inner",
…}`, sealed at rest under the private vault. The core keeps only what its protocols need: lookups
by id, ref, sender and thread, the dedupe and retraction sets, and the backup state. A
retraction by the sender scrubs the target's content on disk; that's storage, so it's the core's.
Edits, reactions, replies, pages, unread counts, lists and search are an app's rules.

**Files are the truth here too.** For messages, the items are the device's only plaintext: the
ratchet keeps no key to open a message twice. So each item, each set member and each config value
is a file of its own in the private tier (`private/items/`: items and config sealed, paths named
only by keyed hashes and app or set names), and `items.sqlite` is an index of them, with the
engines' books beside it. Delete the database and it's built again from the files, and the
engines rebuild their maps by their rules. A transaction's files are written at its commit, after
an intent file naming them, so a crash leaves nothing the next open can't reconcile; a rolled-back
transaction writes no file. Cost: about 0.2 ms more per message; 2,000 items are indexed again in
0.2 s. The files stay on the device (and out of platform backups, C.K.4); history reaches other
devices only through message backup to the box, as before.

A set member's value is sealed too, in its file and in the index, under its set and keyed hash.
That makes the sets the private tier's state for anything keyed by an id: `Items.state(set, key)`
and `set_state`, any value, nothing of the key or the value in the clear (a room's id would be).
Rooms keep their logs and read marks there, and their outbox in config, so they're sealed, out
of the store's device state, and in the state a browser device keeps on its server (C.L.7). The
browser device tells the rooms' sequencers about what it said once the server reports its commits
published, and sends the emptied outbox at once (a sequencer doesn't drop a repeated pointer).

The core opens circle records into items as they arrive, and again for a circle whose keys or
roster changed (and drops a circle's when it's forgotten). Pairwise and group messages become
items as they're received.

### C.X.3 Books: where the engine keeps its work

| | Plain book | Sealed book |
|---|---|---|
| Where | the public store's database and cache | the private tier (`private/items.sqlite`), with the private vault |
| Memo keys | as encoded | keyed hash; the key itself sealed beside it |
| Values | inline or content-addressed in the cache | sealed |
| Change hashes (early cutoff) | SHA-256 | keyed (HMAC), so equal small values can't be confirmed by guessing |
| Entity, item and identity dependencies | ids | keyed hashes |
| Range dependencies on public maps | bounds | bounds sealed; found by keyed hashes of key prefixes |
| Built map keys | encoded tuples | each element that isn't an integer replaced by its keyed hash; integers (times) stay, for order |
| Built map values | encoded | sealed |
| Outputs (files) | yes | no: a sealed engine builds values and indexes only |

What a sealed book's file says without the key: how many rows each rule and map has, their sizes,
times, which rows share a hashed element (one conversation's messages do), and which public maps
were read (their names), as `dmlog` did before it. It doesn't say who talks with whom, what was
said, or which public entities a private rule read.

Blinding is by element, not by key, so a query can ask for a prefix: `(conversation,)` becomes
`(h(conversation),)`, and its entries come back in time order, then hash order. Ordering by
anything other than time inside a sealed map is ordering by hash: stable, but meaningless.

A rule can't put clear text in a sealed map's keys by mistake: every string and byte element is
hashed by the book. Values are sealed whole. Rule names and map names are in the clear.

**Atomicity.** A sealed engine's marks are committed before the public store's change cursor
moves, so a crash at worst marks twice; it never misses a change.

### C.X.4 An app's declarations

An app is a module that registers, at startup:
- **record types** and their schemas (as microblog's `schema.py`);
- **rules** on the public engine (what it publishes) and the private engine (what it shows);
- **reads** (`coulomb/reading.py`): whom it needs read (`wants() -> {iid: Want(locations,
  selections, private, quiet)}`) and what it reads of anyone read for any reason (`of(iid)`: a
  pair's message tags exist for every peer), then its `upkeep()` after a read. The core merges
  every app's declarations into one subscription per person (the union of selections, the whole
  archive covering the rest; private unless some app reads them in public; quiet only if every
  app that wants them says so), keeps the store's subscriptions in line, and runs the read: the
  site's follows are one reader among chat, circles and a browser device's requests;
- **actions**: the writes the UI may call, each a core call (`repo.put`, a sealed record to an
  audience, a message to a thread).

Audiences and delivery are named in the action: a public record (published), a sealed record
for the own box, a circle record, a pairwise or group message (inbox, static tier or sequencer,
as the core chooses from the recipient's services). The core does the federation work.

### C.X.5 Chat as rules

| Map / view | Domain | Built from |
|---|---|---|
| `chat.ref` (thread, ref) | items(dm) | each message: where it is, by ref |
| `chat.ctl` (thread, target ref, at, id) | items(dm) | reactions, edits and deletions, by target |
| `chat.msg` (thread, at, id) → folded message | items(dm) | each shown message, with its edits, reactions, deletion and the message it replies to applied |
| `chat.unread` (thread, at, id) | items(dm) | others' content messages, not deleted |
| `chat.threads` (at, thread) | groups(`chat.msg`) | one row per conversation, at its newest message |
| `chat.words` (word, at, id) | items(dm), items(circle), entities(room) | the searchable text's word prefixes, within the device's storage policy |
| circle and room maps | items(circle), entities(`links` room) | the same shapes for circle chats and rooms (C.G.1 folds them into one set over a scoped source) |

A page is `scan("chat.msg", (thread,), before=…, limit=n)`, the unread count is
`count("chat.unread", (thread,), after=(read mark,))`, and the list of chats is a reverse scan of
`chat.threads`. Search reads `chat.words` for the rarest term, probes the others by key, and checks
each candidate against the message as it reads now.

### C.X.6 Order of work

1. Done: the engine (`coulomb/derive.py`): books, index rules and their domains, scans,
   identity dependencies. Private readers of the public store's change log (a sealed engine,
   the circle opener) are *weak* consumers: they hold back pruning by at most 200,000 changes,
   so a private tier locked for long can't grow the log without bound; one that falls further
   behind finds the gap and reads again everything that depended on the store.
2. Done: private items in the core (`coulomb/items.py`), and the sealed engine over them.
   `dm.sqlite` moves into `items.sqlite` the first time it's opened, keeping its key, so its
   sets carry over.
3. Done for pairwise and group messages: `chat/history.py`'s rules (C.X.5); `dm.py` keeps the
   protocol, `dmlog` is gone, and message search is an index rule following the device's
   policy. Cost: about 1 ms a message to build everything once (the move from `dm.sqlite`, or
   a new rule revision), and a few ms per message after; pages cost what they hold.
4. Done: circle records opened into items by the core (`Circles.opened`: what changed, and a
   circle again when its keys change); circle chats (`chat/history.py`) and the microblog's
   circle feed (`microblog/circles.py`, a sealed engine of its own) as rules, so a circle's
   page, unread count or thread costs what it shows.
5. Done: rooms as rules in chat's sealed engine (`chat/rooms.py`), over every record linked to
   a room: moderation records, reactions and messages are maps; who moderates, who's banned and
   what's hidden are views over them. A new message or reaction rebuilds its own entries and the
   one message it's aimed at; a ban rebuilds that person's messages. The sequencer's order and
   the device's read marks are applied as a page is read.
6. Done: search as index rules of chat's engine for messages, circle records and rooms, with
   the device's policy applied by dropping and touching entries (`set_search`); `wordindex`,
   `search.sqlite` (its policy carried over) and `chat/search.py`'s own indexing are gone.
7. Done: reads declared (`coulomb/reading.py`, C.X.4); the `people_to_read`/`quiet` hooks and
   microblog's own subscription code are gone. A follow or unfollow reconciles every reader's
   needs at once (unfollowing a group's member keeps them read privately, for the group).

### C.X.7 Open

- **Reads as engine rules.** Declarations are recomputed at each sync, not memoized: their inputs
  (dm's groups and pairs, the circles' keys, a room's log) are device state outside the engine's
  sources. They become rules once that state is items or config the engine reads.
- Done: **a room's order and summary** are rules (`room.order@1`, `room.summary@1`) over its log
  and this device's read mark, sealed private state the rules read through `Ctx.state`
  (`Items.set_state` logs a change; the engine marks the rules that read it). **Joined rooms** are
  the rules' input too (items config `chat.rooms.joined`, kept from the box): leaving drops a
  room's entries and search words, joining builds them from what's held.

### C.X.8 What a device keeps

Each device chooses how much it keeps (`coulomb.keep`, a sealed `Store.state`; set in the app under
Devices). New devices keep everything. A web account's browser device (C.L.7) keeps only its private
tier on the server, so its policy is the private tier's config (`Store.settings_in`), set on its
Chat page for its private kinds; the server's own device keeps what its operator chooses. The core
has three kinds and each part may declare more (`keep_kinds()`: a `Kind` with its label, whether
it's private, whether a size applies, and the kind of stored objects it is, if any -- those the
core drops by age and size); the microblog declares public text. Each is limited by days, size,
both or neither:

| Kind | What | Limited by |
|---|---|---|
| private text | the private tier's items: messages, circle and room history | a floor time (`Items.floor`): days, or the newest that fit the size |
| private media | messages' and circles' images, kept still sealed (objects of kind `sealed`) | age kept, then oldest past the size |
| public text | followed sites' posts | days: the window a follow without its own reads (a selection) |
| public media | followed sites' images (objects of kind `blob`) | age kept, then oldest past the size |

- Our own site isn't limited here: a shallow device (C.D) holds only what it reads of it, and gap
  fill and transfers concern the private tier, not the repository's history, so they leave
  shallow sync as it is.
- The private floor is the one rule for every way an item arrives: `Items.add` refuses anything
  older, so receiving, a backup, a transfer or a gap fill can't bring it back, and a device asks its
  other devices only for history above its floor. Raising a limit lowers the floor; what's older
  comes in again only when something sends it.
- Sizes come from the index (each item's sealed size, each object's size), so a size limit is one
  query, nothing opened. Dropped images go from this device only (not journaled: no site loses
  them) and are fetched again when shown, while their author's site has them; a message's sealed
  image may be gone from there by then.
- Applied at each messaging sync (private) and after each read (public media), and at once when
  changed. Images kept before the kinds were told apart count as public.

### C.X.9 The app and its parts

An identity's app is the core's (`coulomb.app.App`): its repository, whom it follows
(`app.follows`), messaging (`repo.dm`), circles (`repo.circles`), how it reads (fetcher,
aggregator) and publishes. Circles and follows are the first parts of every app. What an app adds attaches to it as a part (`microblog.attach(app)`,
`chat.attach(app)`), and the app asks each for what it does:

| A part may be | By | The app |
|---|---|---|
| a reader | `wants()`, `of(iid)`, `upkeep()` | plans one sync for every part (`coulomb.reading`) |
| a renderer | `render()`, `site` | brings its files up to date before a publish; `site` is where (`""`: the root, else a folder) |
| told of a publish | `after_publish()` | (chat: wake-ups, room announcements; microblog: syndication) |
| what people are called | `name(iid)` | `app.name`: the first part that says (else the identity's text) |

**Following** is the core's (`coulomb.follows`): a public `coulomb.follow@1` record, or the same
sealed in the own box, and the identity's "publish who I follow" setting (`coulomb.follows@1` in
the own box; read from the microblog's settings until changed). As a part, follows want each
account followed at its locations and nothing of them; each part says what it reads of anyone
read (`of`): the microblog a followed account's posts in its window, messaging their device keys
and our tags. So an app with chat and no microblog follows, and messages one to one.

**Profiles** are the core's too (`coulomb.profiles`): one public `coulomb.profile@1` per identity
(name, bio, picture: a blob of its own), edited in place, read of anyone read (`of`), and what
`app.name` asks first. Every part shows the same name and picture: the microblog's site and cards,
chat's list and conversations, the app's header. A picture is at most 1 MB (the page scales a
chosen one down to 512 px before sending it) and is fetched from its owner's site the first time
it's shown, not by sync.

Parts don't import each other: chat finds follows in the core and names through `app.name`, so it
runs with no microblog, which isn't even imported. Shared
pieces are the core's (`coulomb.media`: accepted images; `coulomb.dm.REACTION_MAX`). A client
adds its own parts (the web server: what a browser device reads, `Reads`).

A part writes its pages through `app.write_site(part, changes)`: a path is the part's whose `site`
is its longest match (the microblog's is the root; a gallery's could be `gallery/`), so parts don't
overwrite each other's pages, and none writes the protocol's (`coulomb/`).

Each part searches its own (chat: its messages, circle chats and rooms; the microblog: posts, through
an aggregator), so posts don't come up in a search of messages. Open: per-part pieces of the
native app and `Profile`, as the web front end has.

### C.X.10 Records that expire

A record may say when it expires (`"expires"`: ms, after its creation). Past that time:

- **Every device** treats it as gone: `Store.entity` reports it `expired` (not live, no record),
  whatever the author has done. At the next sync (`Store.expire`) the rules that read it are told,
  and others' copies of the record and its images are dropped from the device (not from any site).
- **The author's devices** delete it at the next build (`Repo.expire`): an ordinary deletion, so
  its record and images are erased from the hosts once a checkpoint covers it, and caches purged.
  If none of the author's devices runs, the hosts keep it until one does (a web account's server
  device does it on time); readers hide it all the same.

This holds for honest software. A copy made before then -- a screenshot, a modified client, an
archive that ignores `expires` -- can't be recalled. Content meant to be harder to keep is sealed
and its key released only until it expires (C.X.12).

### C.X.11 Parts' live services; short-lived statements

A part may bring its own live service. Its kind is the part's (`part.service`, e.g.
`nearby.presence`): identities may list it among their services, and a server serves it when named
(`coulomb-serve --roles all,nearby.presence`), found through `coulomb.services.register_role` or a
package's entry point (group `coulomb.roles`). A role is made from a `RoleContext` (the server's
key, its store, clock, network, fetcher and address). A service anyone may use (not only the
identities enrolled) checks each request with `Visitors.visitor`: the identity's authority, fetched
from the locations the request names, the device active, the signature good, the request fresh.

What a device says for a while and never writes to its site is a **statement**
(`coulomb.ephemeral`): signed by one of the identity's devices, with its kind, a body and when it
stops being true (at most a day). A service keeps it until then and hands it on; whoever gets it
checks it against the identity, so a service can withhold statements but not make or change one.

**Nearby** (`nearby/`) is a part built this way: a device says where it is (a map cell, ~5 km, and
a point to ~1 km) to a presence service for a few hours; the service answers, to those who've said
where they are, the statements in their cell and the eight around it; the asker checks each and
sees distances in whole kilometres. Nothing of it is on anyone's site.

### C.X.12 Keys released only for a while

For content meant to be harder to keep than an expiring record (stories, C.X.10), the key isn't in
the record at all. `coulomb.release.seal` seals the data as one of the owner's blobs and deposits
its key with the identity's **release** service (a core kind, normally the owner's own server),
naming the readers and a time, at most 30 days on. The embed holds the blob and the key's id. A
reader's device asks the service (`release`, signed by an active device of the reader's identity,
checked against its authority); the service gives the key only to the readers named (and the
owner's devices), only until that time, and then forgets it (the owner may `revoke` sooner).

- The ciphertext is on the owner's site, and mirrors, caches and archives may keep it; without the
  key it's noise, and after the time no one is given the key. The record expires too, so the
  ciphertext leaves the hosts as well.
- The service sees the keys and who may read: it's the owner's to choose, as their inbox is.
- A reader who kept the key or what it opened can keep it: this narrows who can keep a story, it
  can't stop a determined viewer (screenshots).

### C.X.13 Large files, smaller versions, video

- **Large files** (`Repo.put_large`, up to 256 MB): past 4 MB, a file is kept as chunks, each one
  of the identity's blobs. The embed is `{"id": the first chunk, "chunks": [every chunk, in order],
  "size"}`; readers fetch the chunks they need, each checked like any object
  (`sync.fetch_large`). A record names at most 64 chunks.
- **Smaller versions** (`"variants"`: `[{"id", "mime", "w", "h"}]`, at most 8): thumbnails a device
  made (the core decodes no pixels: the browser's canvas or the platform's image API does), each
  one of the identity's blobs, cleaned as any image.
- Every object an embed uses (`ids.embed_ids`: its id, chunks and versions) is referenced by the
  record, published, withheld, erased and expired with it.
- **Video** (`media.clean_video`: MP4, QuickTime and WebM): a phone writes its position, model and
  times in `udta` and `meta` boxes (and XMP in a `uuid` box). Each becomes a `free` box of the same
  size, zeroed, so nothing moves and the offsets into the media data stay right. WebM (DocType
  `webm`; other Matroska isn't taken) keeps them in Tags, Attachments and the segment's date: each
  becomes a Void element of the same size, and so does any CRC-32; the title, the muxing and
  writing apps and the tracks' names are zeroed in place (EBML lets a string end in zeros). A live
  recording's Segment and Clusters of unknown size are walked to where the next one begins. Frames
  aren't decoded.

## C.H — How things look: hints, render features and layouts

**Status: built (2026-12-17), with the differences C.H.11 lists.** Nothing here changes the
wire format; every new field is an app field (§II.9) or a new record type.

**The thesis.** How an item looks is built like everything else: a pure rule reads its inputs
through `Ctx` and the engine rebuilds exactly what a change touches (§9, C.X). Five layers say
how an item should look; one rule per projection resolves them into a small, checked map; and
rendering turns that map into a fixed vocabulary of tags and CSS classes. No layer carries CSS,
HTML or code, so the CSP (`microblog/views.py`: no inline style, scripts only from the site)
stays as it is, and a projection that doesn't understand a key ignores it.

### C.H.1 What exists today

- **Text:** `microblog/text.py` renders one markdown subset for posts and messages (paragraphs,
  emphasis, code, quotes, lists, links, tags, mentions), built from escaped text only: no tag or
  attribute from user content reaches a page. No headings, inline images or math.
- **Cards:** `microblog/render.py` draws a card the same way on the published site and in the web
  front end; what differs is behind `Links`. One stylesheet.
- **Images:** a post's `embeds` are its own blobs (`{"id", "mime", "alt"}`, with `chunks` and
  `variants` per C.X.13); at most 4 images (`coulomb/media.py`) and 4,000 characters of text
  (`microblog/schema.py`). Only `variants` carry `w` and `h`. `repo.put` accepts other keys on an
  embed, but `microblog.card-data@1` keeps only `id`, `alt` and `mime`.
- **Settings:** a site's settings are sealed in the own box and copied into engine config
  (`MicroblogApp._set_setting`). On a shallow device a change to a `PAGE_CONFIG` key renders the
  whole site once; otherwise routes follow index changes only (`views.routes`).
- **Parts** (C.X.9) write under their own folder; "a gallery's could be `gallery/`".

### C.H.2 Five layers, highest first

| Layer | Who | Where it lives | Reaches |
|---|---|---|---|
| 1. Reader | the person reading | device state | the app's own views only: a static page can't know its reader |
| 2. Curator | whoever shows the item | a `coulomb.presentation@1` record of their own | their own pages |
| 3. Author, this item | the item's author | `hints` on the record, and keys on each embed | everywhere the item is shown |
| 4. Author's defaults | the item's author | per-projection defaults in the box settings | the author's own site |
| 5. Projection's guesses | code | the projection's schema (C.H.4) | everywhere |

A curator is usually the site's owner restyling their own post without editing it, but it can be
anyone showing anyone's item (a gallery of followed photographers). Another person's layer 3 is a
suggestion on my pages: the projection caps it (C.H.7).

### C.H.3 What the author writes

**On the record** (signed with it, erased with it, sealed with it in a circle):

```python
{"type": "coulomb.microblog.post@1", "text": "...",
 "hints": {"weight": "article", "feature": True, "gallery.span": "1x2"},
 "links": [["syntax", "math"], ["hint", "weight=article"], ...],
 "embeds": [{"id": oid, "mime": "image/jpeg", "alt": "...", "w": 6000, "h": 2000,
             "fit": "original", "focus": [50, 30]}]}
```

- **`hints`:** a map of text keys to small values (text, integer, boolean, or a list of up to 4
  of these), at most 32 keys. Two kinds of key:
  - *shared vocabulary*, which each projection reads its own way: `weight` (`glance`, `note`,
    `article`), `feature` (pin or hero), `tone`;
  - *namespaced* keys only one projection reads: `gallery.span`, `gallery.stack`,
    `microblog.collapse`. Others ignore them (as browsers ignore another vendor's CSS prefix).
- **On each embed:** `w` and `h` (the device knows them from the canvas or image API that already
  makes `variants`), `fit` (`original`, `square`, `4:5`, `16:9`), `focus` (`[x, y]`, whole
  percents 0..100 from the left and top, since records hold no floats; or one of the nine names
  below), and `role` (`cover`, `gallery`, `inline`).
- **`syntax` links:** the render features the text uses beyond the base subset, as links
  (`["syntax", "math"]`), so the core `links` index answers "every post of mine that uses math"
  and a feature turned on or off re-renders only those (C.H.6). Searchable hints may be links too
  (`["hint", "weight=article"]`), so "my long posts" is a range read.
- **Long text:** `post@1` stays short. `coulomb.microblog.article@1` adds `title`, a larger text
  limit, and inline images placed by markdown image syntax whose target is `embed:N` (an index into
  `embeds`, so deletion and erasure stay as they are). It is its own type, so a feed can treat it
  as one (below) and old clients that know only `post@1` skip it rather than show a wall of text.
- **Collapsing articles:** `microblog.collapse` takes `auto`, `always` or `never`. The guess
  (`auto`) collapses an article on every list page (feed, tag, month) to its title, cover image and
  first paragraph, linked to the article's own page, which never collapses. The author can set the
  key on the article or as a default (layers 3–4), and a curator can set it for their own pages with
  a presentation record (layer 2), like any other look.
- **Text first:** a record must read sensibly with every hint ignored: bridges (C.L.4), feed
  readers and old clients see only the text and images.

**Presentation records:**

```python
{"type": "coulomb.presentation@1", "links": [["style", target]],
 "hints": {...}, "embeds_look": [{...}, ...]}
```

Owned by the curator, published, deleted and routed like any record. The `style` link lets a
projection read every presentation record about an item with one range read, and lets routes
re-render the pages that show it.

### C.H.4 Schemas and the look rule

Each projection declares, as part of its declarations (C.X.4), a **schema**: for each key, its
allowed values, its default, whether layers other than the author's may set it, its cap for others'
items, and how to guess it (a function of the record, its embeds' `w`/`h`, text length, image
count). The composer builds its controls from the schemas of the projections the site runs.

One pure rule per projection resolves an item:

```python
@eng.rule("gallery.look@1")
def look(ctx, eid) -> dict:          # e.g. {"span": "row", "fit": "original", "focus": "c-t"}
    ...
```

It reads the record (layer 3), the presentation records linked to it (layer 2), the author's
defaults (layer 4, config) and the schema's guesses (layer 5); drops unknown keys and values the
schema doesn't allow; and applies caps. Cards and pages read the look, never the raw hints. A
changed hint recomputes one look; early cutoff stops there when the result is the same. Layer 1
is applied by the app at query time, over the built look, and never reaches a published page.

### C.H.5 Rendering

1. **Parse** with the base subset plus the features the item's `syntax` links name *and* the site
   has on, into a fixed set of node types (paragraph, heading, list, quote, code, image, math,
   footnote, ...).
2. **Feature rules** turn nodes into HTML. A feature is a built-in rule with a versioned ID
   (`md.headings@1`, `md.footnotes@1`, `md.math@1`), so turning one on or bumping it rebuilds what
   used it (C.F's revisions and `touch_config`). Features are curated: §0 makes a standard
   language for third-party build rules a non-goal. A sandboxed form (WASM) can come later.
3. **Output** is built the way `text.py` builds it today: from escaped text and a fixed set of
   tags and attributes, never by sanitizing HTML. Looks become classes from a fixed set
   (`span-1x2`, `row`, `fit-square`, `focus-c-t`), all in `style.css`.
4. **Math** renders to MathML at build time, in Python, because it is the lighter of the two:
   readers get no script and no fonts (browsers draw MathML themselves), the CSP is unchanged, and
   a small pure-Python TeX-to-MathML converter runs on every device that builds (C.D), the Pyodide
   build included. KaTeX would ship a script and its fonts to every reader through `site.js`, or
   need a JS runtime at build time.
5. **A feature the site lacks** (an imported post uses math, my site doesn't run it) is ignored:
   the node's source shows as ordinary text, as it would to a client that knows only the base
   subset.

### C.H.6 Routes and rebuilds

- Hints on the record change the record: the existing routes for an edited post cover them.
- A presentation record is a new type with a `style` link: routes add the pages showing its
  target.
- A render feature turned on or off: the posts with that `syntax` link (one range read), not the
  whole site. The author's defaults for a projection are a `PAGE_CONFIG` key of that projection.
- A new page type gets a route, and `test_shallow_phone_renders_exactly_the_full_site` (or its
  gallery twin) checks it.

### C.H.7 Others' items

- Another author's hints are suggestions on my pages: the schema caps them (no `feature`, no
  `row` span in my feed unless I allow it), and my presentation records override them. Each
  projection sets its own caps in its schema (C.H.4); there is no site-wide cap.
- A presentation record from someone else is used only when the projection renders its target.
  One about an item I don't show, a type I don't render, or with keys my projection's schema
  doesn't have is ignored, not shown and not kept waiting for a later match.
- Their images show only where they do today (`SiteLinks.image`: the owner's own images on a
  published site); a gallery of others' photos links to their sites or uses what a curator
  mirrors with provenance (§8).
- Hints in a sealed record stay sealed with it; a circle's projections resolve looks in their
  sealed engine (C.C.6, C.X.3), so the private book holds them.

### C.H.8 The gallery

Its own projection, not a view of the microblog: a part (C.X.9) whose `site` is `gallery/`, with
its own record types, schema, settings and look rule. Its posts are picture posts
(`coulomb.gallery.photo@1`), with their own comments (`comment@1`, answers one level deep) and
reactions (`react@1`); a microblog post with pictures stays in the feed and is not in the gallery,
and a picture post is not in the feed (2026-12-17, superseding the shared-records plan). Its pages are an identity's images in a CSS grid
(`grid-auto-flow: dense`), with projection settings for columns, gap, default `fit` and order.

| Key | Values | Guess |
|---|---|---|
| `gallery.span` | `1x1`, `1x2`, `2x1`, `2x2`, `row` | `row` when `w/h ≥ 2`, `1x2` when `h/w ≥ 1.6`, else `1x1` |
| `fit` | `original`, `square`, `4:5`, `16:9` | the projection's default |
| `focus` | 3×3 grid: `l-t` … `r-b` | `c-c` |
| `gallery.stack` | boolean: a post's images as one tile | false |

- `focus` is snapped to the nearest of nine positions so it becomes a class; any finer and the
  CSP would need inline styles.
- Layout is per page: pages are boundary-keyed (C.F), so a span change changes one page, never the
  pages after it.
- Thumbnails are the record's `variants` (made by the posting device, C.X.13), used as `srcset`;
  the build makes none.

### C.H.9 Order of work

1. `w` and `h` on embeds (set by the clients that already make `variants`); `card-data` passes
   embed keys and `hints` through.
2. `hints`, the schema shape, and the look rule for layers 3–5 in the microblog.
3. The gallery part: spans, panoramas, fit and focus.
4. `article@1`, headings, inline images and collapsing in feeds; then footnotes; then math (MathML).
5. Presentation records (layer 2); reader preferences in the app (layer 1).

### C.H.10 Decided (2026-12-17)

- Long text is its own type, `article@1`, and collapses in feeds by the `microblog.collapse` look
  (C.H.3), which authors and curators can set.
- Math is MathML at build time, as the lighter choice (C.H.5).
- The gallery is its own projection (C.H.8).
- What a projection can't render is ignored: presentation records about items it doesn't show or
  types it doesn't render (C.H.7), and syntax features the site doesn't run (C.H.5).
- Caps on others' hints are per projection, in its schema (C.H.7).

### C.H.11 As built (2026-12-17)

- **Modules:** `coulomb/media.py` reads `w`/`h` from an image's header (`dimensions`: PNG, GIF,
  WebP, JPEG with its EXIF turn); `microblog/look.py` holds hints, the cascade, caps and the
  microblog's schema (`weight`, `feature`, `microblog.collapse`; `fit`, `focus`, `role`);
  `microblog/tex.py` is the TeX-to-MathML converter (an unknown command shows as `merror`, never
  as an exception); `gallery/` is the gallery part.
- **Calls:** `post(..., hints=)`, `article(title, text, images, hints)`, `edit_post(eid, text,
  hints=, images=, title=)`, `present(target, hints, images)` (one record per item; nothing given
  deletes it), `set_look(defaults=, features_off=)` and `set_reader_look(hints)`, with the same
  names in the app's API, and `look_schema` for a composer.
- **Features** are named `headings`, `images`, `footnotes` and `math`, declared by `syntax` links
  as above. They are not separate versioned rules: the card rule's revision covers them, and
  `microblog.features_off` and `microblog.look_defaults` are `PAGE_CONFIG` keys, so changing either
  renders the site once rather than only the posts with that `syntax` link.
- **Gallery listing (superseded 2026-12-17):** the first build paged over microblog posts with an
  `["media", "image"]` link. The gallery now pages over its own picture posts instead (below); the
  microblog still writes that link, which nothing reads now.
- **Gallery as its own projection (2026-12-17):** `gallery/schema.py` holds the types
  (`photo@1` with a caption, 1–10 images and hints; `comment@1` on a photo, `reply_to` a top-level
  comment; `react@1` keyed like the microblog's) and links `gallery.on`, `gallery.reply`,
  `gallery.react`. The part writes (`post`, `edit`, `comment`, `react`, `delete`), reads those three
  types of everyone followed, and has views for an app (`feed`: me and those followed, or one
  owner, newest first; `photo`: the images, reactions and comments with their answers). The site
  has the grid (`gallery/index.html`, `gallery/page/*`) and a page per post (`gallery/p/<id>.html`)
  with its comments. A caption's and a comment's words are linked there as the site's posts'
  are: @mentions to whose site they meant (`microblog.views.location_of`), +names to squares
  (C.SQ), a caption's #tags to the gallery's own tag pages, as the app's link to
  `/app/gallery/tag/<tag>`: `gallery/tag/<tag>.html` holds my picture posts with the tag, newest
  first, its older pages at `gallery/tag/<tag>/<name>.html`, cut where the site's tag index marks
  its pages (a range with no picture post is no page); `gallery/tags.html` lists the tags, and the
  gallery's pages have tabs for both (All, Tags), as the app's Gallery has. The site's own tag
  pages list picture posts too (their `tag` links are the site's), linked to the gallery's page
  for each, and so does the app
  (`/app/post/<id>` of a picture post goes to `/app/gallery/p/<id>`): a part registers the pages
  of its records in `microblog.views.OTHER_PAGES`, so the microblog imports no part. `Profile` (`GalleryAPI`) exposes `photo_post`, `photo_edit`, `photo_comment`,
  `photo_react`, `photo_delete`, `photos` and `photo`, and renders every part on sync.
- **On or off:** the hosted web app's parts are `social`, `chat` and `gallery`, set by `[web] apps`
  in the config or `--web-apps`; all three by default. With `gallery` the app has a Gallery tab
  (`/app/gallery`: grid and composer; `/app/gallery/p/<id>`; `/app/gallery/people/<id>`) and each
  account's app attaches the part; without it there is no tab and no part, and the microblog's
  pages drop their gallery link. Turning it off leaves pages already published under `gallery/`.
- **Gallery look:** spans `1x1`, `2x1`, `1x2`, `2x2` (guessed `2x1` when `w ≥ 1.8 h`, `1x2` when
  `h ≥ 1.8 w`); `fit` defaults to `square`; `gallery.stack` defaults to true (one tile per post,
  its cover, with a count), false gives each image a tile. `feature` draws a tile at `2x2`.
- **On par with the feed and chat (2026-12-17):** the gallery has what the other two parts have,
  for picture posts:
  - *Notifications* of its own (`Gallery.notifications`: comments on my picture posts, answers to
    my comments, @mentions in captions and comments, reactions), on its own page
    (`/app/gallery/notifications`), counted by a dot on its tab (`Part.synced` sets `acct.dots`,
    which `/app/events` returns) and pushed to the browser like the feed's (`Part.alert`, asked by
    `web_notify` after chats and the feed's). The feed's notifications leave out other parts'
    mentions.
  - *Circles:* a picture post (and its comments and reactions) sealed to a circle
    (`gallery/circles.py`, the box's `coulomb.sealed@1` as the feed's circle posts), shown only in
    the circle's own grid (`/app/gallery/circle/<cid>`), its pictures opened with the circle's key
    (`/app/gallery/sealed/<id>`); the main grid, tags and search are public only, as the feed's.
    Without the social part the gallery makes and keeps circles itself (`/app/gallery/circles`,
    members, invites); with it, a circle's space has a Gallery link beside its posts.
  - *Reading beyond those followed:* Everyone and full-text search of captions through the
    aggregator (its search indexes `photo@1` too: a `type` column, asked by `type`), tags
    (`/app/gallery/tags`, `/app/gallery/tag/<tag>`, with Everyone's), comments from people not
    followed (the aggregator's `linked` op), and a person's page with follow, mute and message.
  - *Writing:* @mentions and #tags linked to the gallery's own pages (and in the composer's
    preview), comments edited and deleted, the whole emoji set, a post's caption and each
    picture's `fit`, `focus` and `role` edited with its `gallery.span`, `gallery.stack` and
    `feature`, a default look in Settings → Gallery, and the outbox for posting while offline.
  - *Moderation:* labels and reports (the feed's labelers and the server's moderators), with
    tiles hidden, blurred or warned of by the same labels as cards.
  - *Turned off:* its pages come down from the site once (`gallery.unpublish`).
  - *Static app:* the same part (`StaticWeb` is the hosted shell); `static_build --apps` chooses
    the parts as `--web-apps` does.
  - *Browser device:* what's sealed to a circle is the browser device's (C.L.7), so it attaches
    the gallery when the server has it and draws the circles' gallery pages (`page_shell`:
    `gallery/circles`, `gallery/circle/...`, `gallery/sealed/...`), opens their pictures and does
    their actions; the rest of the gallery stays the server's, as the feed's posts do. A browser
    device's account gets no push for the gallery's notifications, as for the feed's (only its
    messages wake it).
- **Layers 1 and 2 in the web app (2026-12-27):** Settings → Social → Reading ("Long posts":
  as each says, collapsed, whole) and Settings → Gallery → Reading ("Posts with several
  pictures": as each says, one tile, a tile for each) set the reader layer (`reader_look`,
  this device, never published). A post's page has "On my pages" (long text, and "Featured" for
  my own): a presentation record (`present`; `presentation` reads mine back), nothing chosen
  deletes it. The composers already had hints and articles.
- **Not yet:** the `row` span, `srcset` from `variants`, `["hint", ...]` links, and image looks
  in a presentation from the web (the API takes them; the form keeps only post hints).

---

## C.Q — Limits per account: attributes, groups and overrides

**Status: built (2026-12-17), first cut**, with C.Q.9's (2026-12-27): files, writes an hour, web
posts and uploads, what a web account keeps, inbox items, room posts, bounded open sign-up, New
accounts and invites with groups. C.Q.1 records what the code did before, including the
bug this work fixed.

**The thesis.** On an open server, how much an account may store and do can't be one number in
the config. Every limit is an *attribute* with a registered default; *groups* set attributes;
an account's value is its own override if staff set one, else the **most generous** value among
its groups, else the attribute's default. Every account is in the group *Everyone*, so "change
the default for everyone" is one form. Moderation decisions (C.M) stay separate and above it: a
suspended account writes nothing whatever its limits say.

### C.Q.1 What there was before (master `54ca3a8`)

- **One limit, the host's bytes per site.** `Host.quota` (`QUOTA`, 1 GB; `--quota-mb`,
  `[host] quota_mb`, `COULOMB_QUOTA_MB` on Lambda) applies to every site alike. The site record
  (`host/site/<name>`) keeps `bytes`; `_write` refuses an op whose growth would pass the quota,
  and `_done` adds the batch's change to the record with compare-and-swap, so the *count* survives
  concurrent writers (`test_a_sites_byte_count_holds_with_writers_at_once`). There's no way to
  give one site more or less: the operator's only lever is `drop`.
- **The check isn't atomic.** It reads `bytes` as the request found it. Two batches at once each
  pass against the old count, so a site can end over its quota by about (requests at once) ×
  (batch size): 4 MB batches, up to a 72 MB file each, four large bodies at once per process
  (`BIG_AT_ONCE`), more with several processes.
- **A batch that fails partway isn't counted (a bug).** `apply` writes op by op; when one is
  refused as "full", the ops before it are already stored, but `_done` never runs, so their
  bytes never reach the record. Checked with a throwaway test: five batches of [150 kB file, then
  a 300 kB file that doesn't fit] on a 200 kB quota left 750 kB stored and the count unchanged.
  Repeated, it stores without limit. The same holds for a bucket (`size/` written, `bytes` not).
- **Bytes of file bodies only.** Nothing limits how many files a site has, and each file also
  costs rows the quota doesn't see (`size/`, `modhash`, `modpath`; paths up to 400 characters).
  A gigabyte of tiny files costs the operator far more than a gigabyte.
- **No post limit exists.** What a post may hold is fixed in code (`TEXT_MAX` 4,000 characters,
  `ARTICLE_MAX` 40,000, 4 images of 8 MB, video 256 MB), but nothing counts posts. The host
  *can't*: records arrive in packs and checkpoints, and circle posts are sealed. Only where the
  server acts or receives for someone can it count actions: a hosted web account's posts (the
  server writes them), an inbox's items, a sequencer's pointers.
- **Sign-up is unbounded with `open_signup`.** The host's `claim` and the web front end's
  `/app/signup` take any free name with no rate limit, each new site getting the full quota, so
  the server's total disk has no bound. Signing in and posting in the web app aren't rate limited
  either.
- **Hosted accounts' own folders aren't counted.** A web account's device lives in
  `<web-dir>/<name>/` on the server: its store, its built pages, and the images it keeps of sites
  it follows. Its keep policy (C.X.8, `coulomb/keep.py`) is the account's to choose and defaults
  to keeping everything.
- **Service limits are constants.** Inbox (10,000 items, 20 strangers an hour), prekeys (30
  claims a minute), sequencer (120 posts a minute *per room*, 10,000 rooms), relays, tenants
  (10,000). None can differ per identity.
- **Nobody sees usage.** `Host.sites()` knows each site's bytes; no page shows an author or staff
  how much of the quota is used.
- **What's ready to build on:** roles and `Moderation.can` (a fixed table: owner, admin,
  moderator); the signed, hash-chained log with an index by subject (`log_about`); notices to
  authors; the keyed hash of a request's source address (C.M), already used to rate limit reports.

### C.Q.2 Attributes (built)

Declared in `coulomb/limits.py` (`ATTRS`); whoever enforces one may register it with its own
default (the host registers `host.bytes` with its configured quota):

| Attribute | Shown as | Kind | Default | Counted |
|---|---|---|---|---|
| `host.bytes` | Storage | bytes | the host's quota (`QUOTA`, 1 GB) | what the site keeps now |
| `invites.month` | Invites a month | count | 0 | per calendar month, UTC |

A value is **unset** (look further), a whole **number** (0: none), or **`unlimited`**. Staff type
values as people say them: `2 GB`, `500 MB`, `500` (megabytes: nobody means 500 bytes), `5`,
`unlimited`; blank is unset. Sizes are binary (1 GB = 1024³ bytes), as the quota always was.

**What counts toward Storage (the 1 GB).** Every byte the site keeps on this host: its records
and packs (the CBOR of posts, profiles, follows), its checkpoints, images and video, and the
pages, feeds and styles it publishes. That is what the site costs the server's disk, and it's
the only measure the host *can* take: any path may hold anything, packs mix kinds, and circle
posts are sealed, so the host can't tell "post content" from rendered pages or images from text.
The published pages are a small share (a few kB a post) beside media. Not counted: the server's
own bookkeeping (indexes, moderation rows, preserved copies, withheld stand-ins), a hosted web
account's private folder on the server (its device store and the copies it keeps of sites it
follows; C.Q.9 `web.keep_mb`), and inbox or sequencer items (they're other people's). An app's
posts are therefore limited by bytes, not counted as posts: a server can't count what it can't
read.

**Invites a month.** Invites the account may make to sign up here, each calendar month. Owners'
and admins' own invites aren't counted (they make as many as they like, as before). An account
with 0 (the default) makes none, so today's servers behave as before.

Per-post shape (`TEXT_MAX`, images per post) stays in code: it's part of the schema every reader
agrees on, not a server's choice.

### C.Q.3 Groups, overrides and resolution (built)

- **A group**: `group/<id>` = `{"id", "name", "attrs", "at"}`; names are unique (case aside).
  *Everyone* is the group with id `everyone`; it exists without a row until its values are set,
  can't be renamed, deleted or joined, and holds every account.
- **Membership**: `member/<iid>/<gid>` and `in/<gid>/<iid>` = `{"at", "by", "until"}` (an
  account's groups; a group's members, paged by identity). `until` makes it temporary; it's
  checked when resolving, and the rows' TTL tidies them.
- **Overrides**: `user/<iid>` = `{attr: {"value", "until", "at", "by"}}`, changed with
  compare-and-swap. An override wins over every group, more generous *or* less: it is how staff
  give one account less than its groups.

**Resolution of attribute A for account X:** X's override for A, if set and not ended;
otherwise the most generous value for A among X's groups that set it (Everyone included):
`unlimited` beats any number, a bigger number beats a smaller one; otherwise A's default.

Most generous wins because it's the rule people guess, and it means a group only ever gives: an
account put in *Supporters* never loses something it had from *Everyone*. Restricting one
account is an override, with an end date if it's temporary.

**Caching.** A process keeps `{iid: answer}` (up to 4,096), checked on each use against two
counters, `ver` (bumped by any group change) and `uver/<iid>` (bumped by that account's
memberships and overrides), and the earliest `until` among what it used, so another process's
change or an end date is seen on the next request without anything being pushed.

### C.Q.4 Who changes what (built)

| Who | May |
|---|---|
| owners, admins | make, rename, edit and delete groups; set Everyone's values; everything below |
| moderators | put accounts in groups and take them out; set an account's own limits (either way) |
| the account | see its limits and what it has used; nothing about where they come from |

`Moderation.can` has `"groups"` (owners, admins) and `"limits"` (owners, admins, moderators).
Every change is a signed log entry: `group` (made or edited, with the values before and after),
`ungroup`, `assign` / `unassign` (with the group and end date), `limit` (an override, with its
value, end date and the value before). Entries about an account are in `log_about(iid)`; those
about a group in its own history. The command line acts as the operator: `coulomb-serve mod
everyone [LIMIT VALUE]`, `mod limits SITE`, `mod recount [SITE]`.

### C.Q.5 Enforcement (built)

**Host bytes: reserve, write, settle.** Before a batch writes anything, the host works out its
growth from the sizes it already has (the `site/` row or `size/` row; no file is read) and adds
it to the site record's `bytes` with one compare-and-swap, refusing the batch ("this site is
full") if that passes the account's limit. Then it writes, and afterwards settles the record by
what was actually written minus what was reserved. So two batches at once see each other's
reservations and the limit holds; a batch refused is refused before any write (no more
uncounted files); a batch that fails partway is counted for what it wrote.

At the limit, deletes always go through, and growth of mutable paths (heads, the identity file,
the catalog) is allowed up to 64 kB past the limit, so a full site can still publish its
deletions and move its head. Lowering a limit never deletes anything: the site is served as it
is and can only shrink until it fits. `coulomb-serve mod recount` rebuilds every site's count
from its files, to repair counts left wrong by the old bug; run it once after upgrading.

**Invites.** `Moderation.invite` counts an account's invite against `invites.month` (compare-and-
swap on `used/invites.month/<iid>/<YYYY-MM>`, kept two months), refuses past it, gives the count
back if making the invite fails, and still requires the account to have a site here.

### C.Q.6 Pages (built)

**Moderation → Limits** (all staff; editing groups for owners and admins):

- *Everyone*: a box per attribute (blank: the server's default, shown beside it).
- *Groups*: each with what it gives and how many accounts it has; a form for a new group.
- *An account*: type the start of its site name to find it (one indexed prefix read, 20 results;
  renamed sites are found by their new name too).
- *A group's page*: its name and values; **add accounts by typing their site names** (spaces,
  commas or lines between them, up to 200 at once; if any name isn't a site here none are added
  and the page says which), with an optional end date; its members 50 a page, each with Remove.
- *An account's page*: each limit, what's used, and where it comes from (its own, a group's
  name, or the server default); its groups with Remove and an end date; "add to group" (the one
  list to pick from is the groups, which are few); its own limits with an end date and a reason.

*Near their limits*: at the top of the Limits tab, how many accounts are at a limit, at 80% of it or
more, or were refused by it this month (a write that didn't fit, an invite past the month's), and
a page listing them, fullest first, each linked to its account page. The list is kept as accounts
write, not found by going through every account: `Limits.watch` writes `near/<attr>/<iid>` (or
`near/<attr>/<YYYY-MM>/<iid>` for a counted limit) when a write or an invite leaves an account at
80% or more or refuses it, and deletes it when the account falls back below. The host only calls
it when a site's count is near its limit before or after the write, so most writes cost nothing
more. The page checks each listed account against its limit now, so one whose limit was raised
since drops out at once; one pushed near by a lowered limit appears at its next write, or after
`coulomb-serve mod recount`, which refreshes the list for every site.

No page asks staff to paste an identity, and none lists every account in a dropdown. The log
shows each limits entry with what it changed ("into Supporters until 2027-01-31", "Storage:
10 MB").

**Settings → Limits** (every account): its storage, "X used of 1 GB (N%)"; its invites left this
month when it has any, with a form to make one (the link is shown once, as an admin's is). It
never says where a limit comes from; staff are pointed to Moderation → Invites for theirs.

### C.Q.7 What it doesn't do

- It doesn't limit what anyone writes in their own repository, or publishes elsewhere: a server
  limits what *it* carries and does (C.M's principle).
- It doesn't see inside circles: sealed posts count only as bytes.
- It doesn't bound how many accounts there are (C.Q.9).

### C.Q.8 Migration

No data changes are needed. A server with no groups behaves as before, with the quota from its
config as everyone's storage, except for the two fixes (the reservation, and the slack for
heads). Run `coulomb-serve mod recount` once.

### C.Q.9 The limits next (built, 2026-12-27)

Each is an `Attr` and a check where the act happens; the resolver, pages and log needed no change
beyond periods shorter than a month and New accounts.

- **Periods.** A counted attribute is used up each `minute`, `hour`, `day` or `month` (UTC;
  `limits.period`), its count kept a while past the period. Short periods are listed for staff as
  near a limit only when they are (no write each time).
- **Open sign-up, bounded** (the server's, not an account's: there's no account yet).
  `Host.take_signup(source)`: so many an hour on the server (`--signups-hour`, 100), so many a day
  from one address (`--signups-source-day`, 3; the keyed hash reports use, an IPv6 address by
  its /64, given back when the hour's bound refuses), and none once every site here keeps
  `--budget-mb` together (0: no budget; counted from the site records, a minute old at most).
  Invites always work. The web front end counts its open sign-ups with the address; a device
  claiming without an invite is counted by the hour. Deploy: `coulomb_signups_hour`,
  `coulomb_signups_source_day`, `coulomb_budget_mb`; Lambda: `COULOMB_SIGNUPS_HOUR`, ...
- **`host.files`** (100,000): files per site, reserved with the bytes (net of a batch's deletes)
  and settled after. The site record keeps `files`; a site from before is counted from its rows
  the first time it writes (`Host.files_of`), and `mod recount` counts files too.
- **`host.writes`** (1,200 an hour): write requests (`apply`, `put_if`) per site, from all its
  devices: a client stuck in a loop.
- **`web.posts`** (60 an hour) and **`web.media`** (512 MB a day): what a hosted web account writes
  through the server (posts, articles, replies elsewhere, picture posts, comments) and uploads
  (any action's files but an archive moving in); taken before the action, given back if it fails.
- **`web.keep`** (unlimited by default): a ceiling, in the keep policy itself (`keep.cap`: each kind
  limited by size, at most this), on what a hosted account keeps of others on the server.
- **`inbox.items`** (10,000, the old constant) per identity, and **`room.posts`** (120 a minute,
  across rooms, under each room's own 120) per poster, from the services' moderation.
- **New accounts** (`limits.NEW`): a group with no members, applied by age: for its `days` (7)
  after a site was made here (`Host.born`, the record's `made`; sites from before have none, so
  aren't new), an account takes New accounts' values in place of Everyone's where it sets them.
  It's the one place a group gives less, so a server can start newcomers small; other groups still
  give more. Moderation → Limits has its form.
- **Invites with more room:** staff who set limits make invites that put the account in groups
  (`Moderation.invite(groups=)`, the invites page's Joins boxes); the host adds the memberships
  when the invite is used (logged as the operator's, the reason naming the invite).

### C.Q.10 Decided

- Most generous wins (not priorities); restrictions are per-account overrides.
- Moderators may assign groups and set overrides in either direction; groups themselves are for
  owners and admins.
- Accounts see only their limits, never where they come from.
- First cut: storage (1 GB) and invites a month (0).

---

## C.AP — The fediverse: what federates today, and two-way integration (proposal)

**Status:** steps 0–3 of C.AP.6 built (2026-12-19, C.AP.9), on top of Bridgy Fed, which was then
removed (C.AP.10): what's left is plain webmentions, both ways. The native
`activitypub` role (C.AP.5, steps 4–5) is not, by choice: it costs a live service with per-follower
state and its own moderation. C.AP.1 describes master `c06e8b7`, before this work.

### C.AP.1 What federates today

There is no ActivityPub code in the repository: no actor, WebFinger, inbox, outbox or HTTP
signatures. Everything goes through **Bridgy Fed**, opt-in per identity (C.L.4).

| Direction | What happens | Where |
|---|---|---|
| Out: the site as an account | With Bridgy on, every page carries a hidden `<a class=u-bridgy-fed href=https://fed.brid.gy/>`, and the site's microformats (h-card, h-entry, `u-in-reply-to`, `u-photo`) are what Bridgy Fed turns into an actor and Notes. | `microblog/views.py` (`BRIDGY_FED`, `page`), `microblog/render.py` (`card_html`) |
| Out: new posts | After a publish, `syndicate()` sends one webmention per new public post to `fed.brid.gy/webmention`. Bridgy Fed then fetches the page and delivers a `Create` to followers. | `microblog/app.py` (`syndicate`), `microblog/syndication.py`, called from `coulomb_app/profile.py` after each publish |
| Out: edits | **Mostly not sent.** `syndicate()` walks the `time` index (creation order) newest first and stops at the first post whose modified time is already sent, so an edit reaches Bridgy only if it's to the newest posts. Bridgy Fed needs a new webmention per edit. | `microblog/app.py` (`syndicate`) |
| Out: deletes | **Not sent.** Only live posts are walked. Bridgy Fed needs the page to answer 404/410 *and* a webmention, so a deleted coulomb post stays on Mastodon. Moderation's withholds (C.M) don't reach the fediverse either. | same |
| Out: circle posts | Never (only public posts). | `syndication.py` |
| In: replies, likes, boosts, follows | Bridgy Fed turns them into **webmentions to the site's `rel=webmention` endpoint**, if it has one; otherwise they're only on Bridgy Fed's own notifications page for the site. Coulomb can *advertise* an endpoint the user picks (e.g. webmention.io) but never reads what it received (C.L.4: "showing received mentions not started"). | `views.py` (`<link rel=webmention>`), `hosted.py` Open web settings |
| In: following fediverse accounts, replying to or liking their posts | **Not possible.** A reply's `reply` link must be a coulomb entity id, so there is no way to reply to a URL; nothing reads a fediverse account. | `microblog/schema.py`, `microblog/app.py` (`post`) |

So the guess is right: the fediverse can see coulomb posts (through Bridgy, if turned on), but
nothing anyone there does comes back into coulomb. A coulomb reader sees replies only from coulomb
accounts: those they follow on the published site (`microblog.replies@1` reads the local `links`
index), plus strangers' coulomb replies in the app via the query service (`more_replies`, C.A),
looked up and never imported.

Two smaller gaps in today's path, independent of everything below:
- **Edits and deletes** should be sent (C.AP.6 step 0).
- **Handle.** Without `/.well-known/webfinger` redirects, the site's fediverse handle is
  `@domain@web.brid.gy`. A custom one needs host-meta and WebFinger redirected to Bridgy Fed,
  which GitHub Pages can't do; our content host could.

### C.AP.2 What "two-way" can mean, in order of cost

1. **See** what the fediverse does with your posts: replies, likes, boosts, follows, mentions, in
   the app (under the post, in notifications).
2. **Show** chosen replies on the published site, next to coulomb replies.
3. **Act** on fediverse posts: reply to, like or boost a fediverse post from coulomb.
4. **Follow** fediverse accounts and read them in the app's timeline.
5. **Be** a fediverse server: our own actor, inbox and delivery, instead of Bridgy Fed.

1 and 2 are where most of the value is, and they work with Bridgy Fed. 3 works through Bridgy Fed
too (a post with `u-in-reply-to` / `u-like-of` / `u-repost-of` a fediverse URL, plus a
webmention). 4 needs a live inbox that accepts pushed posts: Bridgy Fed can follow on the site's
behalf (`u-follow-of`), but delivers followed posts to nothing a static site can read, so 4 really
needs 5.

### C.AP.3 Where inbound content lives

The rule from C.A.8 holds: **others' content is looked up, not imported**. Fediverse content isn't
signed by a coulomb identity, so it can't be verified the way a stranger's coulomb reply is. What
we can verify is the transport: a webmention's source page links to the target, or an
ActivityPub request is signed by the actor's key (C.AP.5). So:

- **Inbound items live on a live service, per account, bounded and expiring**, like the inbox's
  items (C.B.9). They are never in anyone's repository by default, never on published pages by
  default, and never counted against `host.bytes` (C.Q.2: other people's items aren't).
- **The app reads them** the way it reads `more_replies`: under each post, with the post's count
  shown as "n from the fediverse", and in notifications. That's projection-free: a reader-side
  lookup, kept for a few minutes.
- **Showing one on the published site is the author's act.** "Show on my site" publishes a record
  in the author's own repository:
  ```python
  coulomb.microblog.remote@1  {"links": [["reply", post], ["root", root]],
                               "url": the remote object's id, "kind": "reply" | "like" | "repost",
                               "who": {"name", "handle", "url"}, ?"text": plain text, ?"at": ms}
  ```
  It is the author's record, signed by their device, so it syncs, renders and routes like any
  reply: `microblog.replies@1` and the counts pick it up through the ordinary `reply` link, it works
  in circles (a circle post can show approved remote replies to members only), and a shallow
  device routes it as a new reply. `text` is the remote content reduced to plain text (HTML
  stripped, then rendered by `render_text`, so no remote markup reaches a page). Remote avatars
  and images are **not** copied or hot-linked: the site CSP is `img-src 'self'`, so the card
  shows the name, handle and a link.
  Likes and boosts could be counted rather than listed: one record per remote like would be
  noisy, so "show counts on my site" could be one record per post, `{"likes": n, "reposts": n}`,
  updated by the author's device (open question).
- **Deletes follow.** When the source sends a `Delete` (or a webmention source starts answering
  410), the author's devices delete the matching `remote@1` record on their next sync, without
  asking: it was only ever a copy of someone else's words.
- **Policy per account**, in the personal box like the Open web settings: show nothing; show
  everything in the app (default); auto-publish replies from accounts I follow on the fediverse;
  hold the rest for approval.

### C.AP.4 Step one: reading what Bridgy Fed already sends

Bridgy Fed already turns replies, likes, boosts and follows into webmentions. Two ways to read
them, both small:

- **A receiver of our own: a `webmention` role** on `coulomb-serve`. On a hosted server it's
  advertised automatically when Bridgy is on (the account can still name another receiver).
  - `POST /wm/<site>`: `source`, `target`. The target must be a page of that site. Accept with
    202, verify asynchronously: fetch `source` with `public_request` (https, public addresses only,
    checked on the connection, no redirects or each redirect re-checked), cap the size, check it
    links to `target`, parse its microformats for kind, author and text. Bridgy Fed's sources are
    `fed.brid.gy/convert/...` pages, so its replies parse like any IndieWeb reply.
  - Store `{kind, source, author, text, at}` per site and target, capped (C.AP.7). Re-sending the
    same source updates it; a source that 404s/410s on re-check deletes it.
  - Wake the account's devices (layer 1) so the app shows it at once.
- **Or read a service the user picked** (webmention.io's JSON API) from the app, for static-only
  identities with no live server at all. Same display, polled when the app polls.

Either way this also covers ordinary IndieWeb webmentions, which C.L.4 left at "advertising done".

### C.AP.5 Native ActivityPub: an `activitypub` role

Worth doing once 1 and 2 have shown what's wanted, or for 4. It's the C.L.4 row that was "a future
`activitypub` role". It's a live service by nature (an inbox that's pushed to, and delivery to
every follower's server), so it's an optional layer like the push service: without it, Bridgy Fed
still works and the static site is unchanged.

**Consent and keys.** An identity opts in with an authority field, like `aggregate` (C.A.1):
```python
"activitypub": {"server": "https://coulomb.example/", "handle": "alice"}
```
signed by its admins, naming the one server that may speak for it. The server makes an actor key
of its own for the account (RSA-2048 for Mastodon's HTTP signatures; Ed25519 alongside later). It's
not the identity's key and can't sign coulomb records: a compromised AP role can post to the
fediverse as alice, but can't touch her repository. Withdrawing the field makes the server send
`Delete` for the actor and stop.

**Outbound as a projection.** What the fediverse fetches is derived, like the feeds:
- a `activitypub` part (C.X.9) whose rules render `ap/actor.json`, `ap/outbox/<page>.json` and
  `ap/post/<id>.json` (an AS2 `Note`, or `Article` for `article@1`) from the same records the HTML
  comes from, O(change) like every other page. Public posts only; circle posts never.
- The live role serves WebFinger (`/.well-known/webfinger?resource=acct:alice@server`) and the
  actor's `inbox`, `followers` and `sharedInbox`, and serves the derived JSON with
  `Content-Type: application/activity+json` (a static host serves `.json` as `application/json`,
  which some servers refuse: one reason the role, not the static host, answers fetches).
- **Delivery follows writes.** The content host already knows each batch's changed paths (the CDN
  purger uses them). A changed `ap/post/<id>.json` becomes `Create` or `Update`; a removed one
  becomes `Delete`; a moderation withhold or suspension (C.M) becomes `Delete` too. One delivery
  per distinct shared inbox, queued in the KV store, retried with backoff for a few days, then
  dropped (and that follower's server marked unreachable after repeated failures).
- **Handles.** `@alice@server` by default. A personal domain can point at it with a static
  `/.well-known/webfinger` file (one user per domain, so the query string doesn't matter), which
  GitHub Pages can serve.

**Inbound.** `POST` to the inbox:
- **Signatures.** Require an HTTP signature (draft-cavage `rsa-sha256` today; RFC 9421 as servers
  adopt it) covering `(request-target)`, `host`, `date` and `digest`; check the `Digest` against
  the body, `Date` within a few minutes, and that the key's owner is the activity's `actor`. Fetch
  and cache actor keys by `keyId`; refetch once on failure (key rotation). Ignore LD signatures.
  For an activity relayed by a third party (inbox forwarding), or an `object` whose id's host
  isn't the actor's, fetch the object from its own id instead of trusting the body.
- **What's taken.** `Create(Note)` with `inReplyTo` one of our objects, or mentioning the
  account; `Like`, `Announce` and `EmojiReact` of our objects; `Follow`, `Undo`; `Update` and
  `Delete` of things already stored; `Delete` of an actor (drop all its items). Everything else is
  answered 202 and dropped. Follows are accepted automatically by default, or held for approval
  (`manuallyApprovesFollowers`), per account.
- **Following them (step 4).** `Follow` sent from the app; their `Create`s then arrive in the
  inbox and go to the account's bounded store; the app shows a "fediverse" timeline next to the
  coulomb one. Nothing of theirs goes into the repository unless the user replies or approves
  (C.AP.3). The follow list itself is a box record (private, as coulomb follows are by default).
- **Acting on their posts (step 3).** Needs one schema change: a reply, like or boost whose target
  is a URL, not an entity id. Proposed: keep `reply`/`root` for entity ids and add
  `"reply_url": url` (and `like@1`/`repost@1` with `"url"`), rendered with `u-in-reply-to` /
  `u-like-of` / `u-repost-of` the URL, so it also works through Bridgy Fed. Mentions of
  `@user@instance` resolve through WebFinger when posting and render as links to their profile.

### C.AP.6 Order of work

0. (Done for plain webmentions, 2026-12-27, C.L.4: edits, deletes, per-post choice; withholds
   not.) **Fix today's Bridgy path** (small, no new services): send a webmention for edits (track the
   last-sent modified time per post, or walk changed posts from the publish round rather than the
   `time` index) and for deletes and withholds, after the page answers 404/410. Make sure a
   deleted post's page is removed from the site, not left as a stale file.
1. **See** (C.AP.4): the `webmention` role on hosted servers, a webmention.io reader for static
   identities, display in the app (under posts, counts, notifications).
2. **Show** (C.AP.3): `remote@1` records, the per-account policy, delete-following.
3. **Act** through Bridgy Fed: `reply_url`, URL likes and boosts, `@user@instance` mentions.
4. **`activitypub` role**, outbound first (actor, WebFinger, delivery of Create/Update/Delete),
   then inbound (signatures, the store, moderation hooks), replacing Bridgy Fed for hosted accounts
   that opt in. Migration from a Bridgy Fed actor: send `Move` from the old actor if Bridgy Fed
   supports it, else announce the new handle.
5. **Follow** fediverse accounts: the fediverse timeline in the app.

### C.AP.7 Limits, moderation and abuse

- **Limits** (new C.Q attributes, enforced by the role that stores or sends):
  `fedi.items` (inbound items kept per account; default e.g. 10,000, oldest dropped),
  `fedi.days` (how long they're kept; e.g. 90), `fedi.follows` (fediverse accounts followed),
  `fedi.deliveries.day` (outbound deliveries a day; a 10,000-follower account costs one delivery
  per *server*, not per follower, through shared inboxes). Approved `remote@1` records are the
  author's own and count toward `host.bytes`.
- **Rate limits** per remote actor and per remote domain on the inbox (like the inbox's 20
  strangers an hour), and on the webmention receiver per source domain. Request bodies capped
  (e.g. 256 kB); text kept capped at `TEXT_MAX`.
- **Media.** Remote images are never fetched or stored by default. Later, a tap-to-load through
  the cache role (C.A.3) with its size caps and hash blocklists.
- **Server moderation (C.M).** New subjects: a remote actor and a remote domain, each *block*
  (refused at the inbox, nothing stored, existing items dropped) or *silence* (stored, shown only
  to accounts that follow them). Optional import of a shared domain blocklist chosen by the
  operator. Reports on remote items go to the C.M queue with the remote id, and optionally a
  `Flag` to the remote server. Withholding one of our posts sends `Delete`.
- **Per account.** Block or mute a remote actor or domain (box records, like coulomb mutes);
  default "replies from people I don't follow need a tap to see" in the app.
- **SSRF.** Every fetch of a URL named by a remote party (actor documents, keys, objects,
  webmention sources) goes through `public_request` (https, public addresses checked on the
  connection itself, redirects re-checked), with size and time caps. Webmention sending does since
  2026-12-27 (C.L.4).
- **Spoofing.** Never trust an `actor` or `attributedTo` that doesn't match the signing key's
  owner; never take an object's content from a third party's body (fetch by id); refuse
  activities whose ids are on a different host from their actor. Webmention sources are
  re-fetched before any update or delete takes effect.
- **Privacy.** Followers-only and direct fediverse posts addressed to the account are kept, but
  never shown on published pages and never offered for "Show on my site". Our outbound posts are
  `Public` only; circle posts never federate.

### C.AP.8 Open questions

1. Is seeing replies in the app (steps 0–2, Bridgy-based) enough for now, or is a native
   `activitypub` role (steps 4–5) wanted soon?
2. On the published site, should approved remote replies show their text, or only a link and the
   author's name?
3. Default inbound policy: show everything in the app, or hold replies from people you don't
   follow?
4. Likes and boosts on the site: counts only, a list of names, or nothing?
5. Handles: `@name@server`, or personal domains by a static WebFinger file, or both?
6. Should the `activitypub` role be opt-in per account (like Bridgy now) or on by default for
   hosted accounts?
7. Should the operator be able to subscribe to a shared domain blocklist, and which?

### C.AP.9 As built (2026-12-19)

Decided with Matthew: no native ActivityPub for now. Bridgy Fed stays the bridge, and each
account chooses where what comes back is received: **this server's own receiver** (the
operator pays for it) or **webmention.io** (a free outside service, which the account signs in to
itself). Both answer the same jf2 feed, so the app reads either alike.

**Out.**
- Each render notes the post pages it wrote or removed (device state `syndication.queue`), and
  `syndicate` sends a webmention for each post that is new or edited since the last one sent (its
  modified time is newer). A page re-rendered for another reason (a reply arrived, the profile
  changed) isn't sent: its post's time hasn't changed. Edits and deletes are sent as C.L.4 says. `microblog/app.py` (`render`,
  `_note_for_syndication`, `syndicate`).
- A post can reply to, like or boost a page elsewhere: `post(text, web=("reply" | "like" |
  "repost", url))`, stored as a `reply-url`, `like-url` or `repost-url` link and rendered as
  `u-in-reply-to`, `u-like-of` or `u-repost-of`, so Bridgy Fed delivers it to the fediverse post.
  A like or boost has no text and is a small card on the site (Bridgy Fed reads its page);
  deleting it is the undo. Public only. `microblog/schema.py` (`post`, `web_of`),
  `microblog/render.py`.

**In: the receiver** (`coulomb/webmention.py`, role `webmention`, in `--roles all`).
- `POST /wm/<site>` takes `source` and `target`. The target must be a page of a site hosted here,
  whose account isn't suspended. The source is fetched at once (https only; public addresses
  checked on the connection with `transport.public_fetch`; each of at most 3 redirects checked
  again; 1 MB): it must link to the target, and its microformats say what it is (reply, like,
  boost, bookmark, mention), by whom, and its plain text (2,000 characters). Sent again, it's
  checked again: changed, it's replaced; 404/410 or no longer linking, it's deleted.
- `GET /wm/<site>/mentions.jf2` (`since`, `sort-dir`, `per-page` up to 100, `target`) answers in
  webmention.io's jf2 shape. It's public, like Bridgy Fed's own notifications page: it holds
  what the sources publish.
- Limits: 5,000 items a site for a year (oldest dropped), 120 webmentions a site an hour and 30
  from one source host. Items aren't counted toward the site's storage (C.Q.2).
- **Queued (2027-01-01).** A POST that passes the checks needing no fetch is answered 201 at
  once, its status page (`/wm/<site>/status/<id>`: queued, accepted, deleted or rejected, kept a
  day) in `Location`, and checked on the receiver's own threads (2 per process, at most 200
  waiting, then 503): a slow or hostile source holds one of those, never a request. The same one
  sent again while it waits is that one. The page's id is random, so only its sender can find it
  (one made from the two addresses would let anyone look up whether a site's mention was turned
  away), and a check that breaks says "couldn't check it" there; the server log has why.
- **Authorship:** a post with no `p-author` is its page's owner's, the page's h-card outside any
  post (a personal site often marks its owner once, in its header).

**In: the app** (`microblog/fediverse.py`).
- Settings (`set_syndication(..., receive, feed, token)`, in the box with the rest):
  `syndication.own_receiver(server, site)` or `syndication.webmention_io(domain, token)` give the
  receiver to advertise, its feed and the read token. The web app's Open web settings offer both
  (the server's only where it runs the role), or naming any other receiver as before.
- `refresh` reads what's new since the last read (at most every 30 s) into device state, never
  published: the newest 500. `for_post` reads one post's items when it's looked at (cached 2
  minutes), so what senders deleted is gone too.
- Web app: Notifications shows the newest from elsewhere; a post of mine lists its replies, likes,
  boosts and mentions from elsewhere; **From elsewhere** (`/app/elsewhere`) lists them all, with
  Like, Boost and Reply on each, and a form to reply to, like or boost any post by its address.

**Each account's choice** (Matthew, 2026-12-19: reading what comes back is an option per account,
like bridging out). Settings: "Read them, and show them in the app" (off by default: nothing is
read, and the server's receiver answers 404 for the site), which receiver, and which replies the
site shows, `display`: **"choose"** (only those I choose, the default) or **"all"** (every reply,
shown as it's read, except those I hide). Turning reading off takes every reply from elsewhere off
the site. The server's receiver takes a site's webmentions only while its account has chosen it
(`Webmentions.enable`, set by the web app when the setting is saved); turning it off drops what
was kept for that site.

**Hiding** is the curator layer's `hidden` hint (C.H), the same for every kind of item
(Matthew, 2026-12-19: one framework for curating and hiding). A hide is a presentation record of
mine about the item, `{"links": [["style", target]], "hints": {"hidden": true}}`:
- **A coulomb reply** to my post (`App.hide_reply`) or **a comment** on my picture post
  (`Gallery.hide_comment`): the target is its entity. `microblog.replies@1` (and so the counts,
  the trees and the feed) and the gallery's photo page leave it out, with the replies or answers
  under it; it's out of my notifications too. It isn't deleted: it's theirs, on their site.
- **An item from elsewhere** (`fediverse.hide_item`): the target is its address; `"all"` on an
  author's address hides everything from them. It's out of Notifications and From elsewhere,
  taken off my site, and not shown there again with "all".
- **Public, like every presentation record.** Anyone reading my records can see what I hid (as
  with Bluesky's hidden replies); the reply's absence from my site showed it anyway. Routing is
  the presentation's: a `style` link changes the pages that show the item, so a shallow device
  renders only those.
- **In my app only**: the same record kept in the box (`public=False`): my site still shows it,
  my app leaves it out (`App._app_hidden`, the gallery profile's skip).
- `App.set_hidden(target, value, public)` writes either kind and keeps the record's other hints;
  `App.hidden_marks()` lists both. The web app has **Hide** and **Hide in my app only** on others'
  replies to my posts and on items from elsewhere, **Hide** on comments on my picture posts, and
  **Hidden by you** with Unhide under each post (From elsewhere lists hidden addresses).

**Showing a reply on my site** (`fediverse.show`): a `coulomb.microblog.remote@1` record of mine,
linked `["reply", post]`, holding the reply's address, author's name and link, plain text and time,
and which receiver it came from. It renders as a reply in the post's tree (`card remote h-cite`,
an identicon, no picture: the CSP stays `img-src 'self'`), counts as a reply, routes like one on a
shallow device, and works on every page that shows replies. When the receiver no longer has it
for that post (its sender deleted it), the app deletes the record the next time it reads that
post. **Hide** deletes it. Likes and boosts are shown in the app only.

**Not done:** an authenticated way for a device that isn't on the hosted web app to turn the
server's receiver on; a wake-up when something arrives (the app reads when a page is opened); counting
fediverse items in the unread badge; `@user@instance` mentions in posts; showing likes and boosts
on the site; checking shown replies that nobody looks at again; a server-wide domain blocklist
for the receiver; the native `activitypub` role (C.AP.5).

### C.AP.10 Bridgy Fed removed: webmentions only (2026-12-19)

Bridgy Fed keys a web account by **domain**: the site's home page is the profile, so one domain is
one account. Hosted sites live at a path (`{sites_url}{name}/`, e.g. `social.mspells.app/s/alice/`),
on every coulomb server, so none of them can be bridged. Only the no-server web app publishing to
GitHub Pages at a custom domain could be. This should have been checked before C.AP.9 was built on
it. Decided with Matthew: drop it, and keep what works for every site.

- **Gone:** the "Bridge to the fediverse and Bluesky" setting, the `u-bridgy-fed` link and the
  webmentions to `fed.brid.gy`, including the ones for deleted posts. A saved `"bridgy"` is
  dropped by `syndication.clean`, and opening the app clears the `microblog.bridgy` config,
  which re-renders every page once without the link.
- **Kept, unchanged:** receiving (this server's receiver works for sites at a path; webmention.io
  names its accounts by domain, so it may not suit a site at a path; untested), the app's From elsewhere,
  showing and hiding replies, `remote@1`, and posts that reply to, like or boost a page by its
  address. Those are sent as webmentions to that page when telling linked pages is on.
- **Telling linked pages** sent for new and edited posts only; since 2026-12-27 (C.L.4) a delete
  is sent again, to the pages told of the post, as the Webmention Recommendation asks.
- **Mastodon and Bluesky:** they don't send webmentions. Classic Brid.gy (`brid.gy`, not
  `fed.brid.gy`) signs in per person: when someone's Mastodon or Bluesky post links to their
  coulomb post, it polls for replies, likes and reposts (about every 30 minutes, the 30 newest
  posts) and sends them as webmentions to the linked page's endpoint. That needs no code here.
  Its docs ask a site at a path for a `rel=me` link from the domain root when publishing; whether
  backfeed needs it too is untested.
- Internal names (`microblog/fediverse.py`, the `fedi-*` actions, the `fediverse.*` device state)
  keep their names; the words people read say "other sites".

After a first real test on `social.mspells.app` (a gist sent by curl):

- **Coulomb's words.** On items from other sites the actions are Reply and **Repost** (not
  "Boost"), and there is no Like: coulomb's own answer is an emoji reaction, which has no web
  equivalent. A `like` web post can still be made through the API; the app doesn't offer it.
- **A post's public address.** Each of my public posts in the app links to its page on my site
  ("Public page"), to share it or to name it as a webmention's target.
- **Plain-text sources.** A source that isn't HTML counts as a mention when its text names the
  target's address, as the Webmention spec suggests for plain text (`webmention.parse_text`); an
  HTML source must still link to it.


---

## C.LK — Posts about a page elsewhere (built, 2026-12-19)

Decided with Matthew: talking about links is a microblog feature, not a projection of its own.
A post about a page is a post; finding the others about the same page is a lookup.

- **Quote or reply.** `post(text, web=("quote" | "reply", url), card=...)`: a `quote-url` link (new)
  or a `reply-url` link, rendered as `u-quotation-of` (an `h-cite` card: receivers list it as a
  mention) or `u-in-reply-to` (a comment on that page). A quote may have no text. Like and repost by
  address are unchanged. Edits keep the page and its card (they used to drop the link).
- **Canonical addresses** (`syndication.canonical_url`): scheme and host in lower case, no default
  port or fragment, an empty path as `/`, and a fixed list of tracking parameters dropped (`utm_*`,
  `fbclid`, `gclid`, ...). Everything else is kept: `www.` and a trailing slash can be other pages.
- **Cards** (`microblog/linkcard.py`): the page's title, site name and description, read once by the
  posting device and kept on the post as `web_card` (plain text, cut to 200/100/300 characters, the
  same cut applied to others' records). Readers never fetch. On the hosted app the server fetches:
  https only, public addresses checked on the connection, each of up to 3 redirects checked again,
  512 kB, HTML only, 30 cards an hour per account and 10 fetches a minute per site, each address
  kept a day. Never a picture. Any failure: the post goes without a card.
  A page that marks up a post (an h-entry: most IndieWeb sites) also gives its author and text
  (`author`, `text`: 100 and 500 characters, `webmention.entry_of`, 2027-01-01): a note's card
  shows who said what, where its tags gave only a site name, and its title isn't its text again.
  A card's microformats are its own `h-cite`'s (inside the post's h-entry, loose ones would become
  the post's name, URL and author).
- **The page itself (2027-01-01).** A post about a page names where its link leads: the address
  after redirects, or the one the page gives itself on the same site (its `rel=canonical`, else
  its post's `u-url`), read with its card (`linkcard.Cards.address`). A feed reader's or a share's
  link is often a redirect or another form of it, and a webmention to that isn't one the page's
  receiver takes. Another site's address (a copy naming the original) is never taken, nor a
  redirect to plain http.
- **Reply context.** A reply's card is its `u-in-reply-to`, an `h-cite` with the page's title,
  author and words, as a quote's is its `u-quotation-of`: a receiver or reader shows what it
  answers. The "replying to" line above it is a plain link.
- **Sharing from anywhere.** The installed app's share target (`/app/share`; a static app's
  `share`, beside it) opens the link page on where the link leads (`hosted.shared`), with the
  rest of what was shared in the box, unless it's only the page's title; `as=reply` starts it as
  a reply. Settings › App offers the same address as a bookmarklet (the page and its selected
  text) and for a feed reader's "send to" (`…/share?url=` and the page's address), so any
  reader, whatever it reads, hands its pages to the app.
- **Composer.** A Link button beside Images makes the post a link post: the page's address, and
  Quote (the default) or Reply.
- **Other posts on a page** (`App.about_link`; `/app/link?u=`): the posts that quote, reply to or
  repost it, newest first: those held here (mine and those followed: a `links` range read per
  relation, canonical and as-typed addresses), or Everyone (a hosted server's own sites through the
  directory, else the aggregator's `linked` op, each card checked to name that page). Every card's
  page links there. A published site lists only its owner's posts.
- **Preview and drafts.** The composer's Preview shows the card the post will carry (`/app/preview`
  with `link`, read through `link_card`, so posting then finds it kept). A draft keeps the page and
  Quote or Reply: in the tab, with the rest of the form, and in the box (`save_draft(link=, link_as=)`).
- **Ranking (2026-12-27):** a page's posts are in the order of the feed they're like: Home's for
  those I follow, Everyone's for everyone's (`App.ranked_cards`; `about_link(ordered=True)` in the
  API); a circle's stay newest first. Not done: communities.

## C.CP — Circles have what public posts have (built, 2026-12-20)

Rule from Matthew: whenever a feature is added, circles get the same treatment as public posts.
Each feature below works in a circle as it does in public, kept inside the circle; the last list
is where a circle differs, and why.

- **Link posts (C.LK).** A circle post quotes or replies to a page (`post(..., web=, card=,
  circle=)`, the Link button in a circle's composer). The card is read the same way (on the hosted
  app, the server's checked fetch) and sealed in the post with the rest. The circle's link page,
  `/app/link?u=…&circle=…` (`about_link(url, circle=)`), lists that circle's posts about the page,
  read from the circle scope's `links` map; a circle post's card links there. The public link page
  never lists them. Drafts keep their circle (`save_draft(circle=)`), so a circle's draft can't be
  posted in public.
- **Looks and render features (C.H).** A circle post's card carries `look` (reader, curator,
  author, the author's defaults: `card_look`, as the public card) and the render features.
  Articles collapse in a circle's feed as they do on Home.
- **Presenting (curator layer).** `present()` on a circle's post keeps my presentation record
  sealed in its circle (members can read it, as anyone can read a public one) and applies in my
  app. The gallery reads the same record for a circle's picture post.
- **Hiding (C.AP.9).** `hide_reply` under my circle post, and `hide_comment` on my circle picture
  post: the hide is a presentation record sealed in the circle. Every member's app leaves the
  reply (and what's under it, and its count) out, because the circle's feed is where members read
  my posts, as my site is where readers read my public ones. "Hide in my app only" stays in the box.
- **Notifications.** Replies, quotes, mentions and reactions in my circles about my posts or me,
  read from the circle engine's `mb.cnote` map (by whose post it's about, newest first: no scan).
- **Tags and articles.** `["circle", cid, "tag", t]` and `["circle", cid, "articles"]`
  (`/app/circle/<id>/tag/<t>`, `/app/circle/<id>/articles`); a circle post's tags link to the
  circle's tag page. The circle's feed follows each author's `articles_in_posts`, as Home does.
- **Archive.** Circle reactions are exported (with their circle), drafts keep their circle and
  link, and link posts (public and circle) keep their page and card.

**Where a circle differs, and why** (each would carry a circle's content out of it):
- No reposts: a repost shares to the reposter's followers.
- No reports or labels: those go to labelers or the server's moderators, outside the circle.
- No webmentions, no like or repost of a page by address, no public page, no From elsewhere: each
  exists to tell a site outside, or to be read by one.
- The link page has no Everyone tab: Everyone is the aggregator's public index.

## C.RK — Ordering by what readers weigh

**Status: built (2026-12-20). Step one: the live app's Home, ranked within each page (C.RK.9).
Step two: a writer's Top pages, from raw values per month (C.RK.10). Step three: a reader's own
order of them, in site.js (C.RK.11).**

**The thesis.** Date order stays the spine: pages are still cut by time. Within a slice of
time, posts can be ordered by a score that is a plain inner product: weights in [-1, 1] times
percentiles in [0, 1] of a few attributes ("axes"). Percentiles make every axis the same scale,
so a weight means the same on each, and a heavy-tailed count can't drown the rest. Everything
is a lookup or a binary search per post, a reader can see why a post ranked where it did, and
nothing here needs a model, a service or anyone's history but the records already held.

### C.RK.1 Why slices, not one ranked feed

A score over the whole feed has four problems, and ranking only inside slices of time solves
each:

- **Age as a percentile is bounded.** Its penalty saturates at 1, so last year's best post
  outranks last week's forever. Inside a slice an old post can never pass a newer slice.
- **Paging breaks while scores move.** Pages stay cut by (created, owner, digest), as the site
  and Home already are; a changed count only reorders within its page.
- **Static rendering stays O(change).** A new reaction can reorder only the page holding its
  post, never every page.
- **The age weight becomes one plain choice: slice length.** One post per slice is pure date
  order; a day or a week is mostly ranked. "Top this week" is a one-week slice.

The price: a great post can't climb past a newer slice.

### C.RK.2 Axes

By what they depend on, which decides where they can be used:

| Group | Axes | Changes | Usable in |
|---|---|---|---|
| Fixed when posted | length (words), article, media (images), starts a thread, quote, author's emphasis (`feature`) | never | everywhere |
| Engagement | reactions, discussion (distinct people in the thread), amplification (reposts + quotes), outside reach (webmentions) | settles at 7 days (C.RK.3) | everywhere |
| Author | posting rate (posts in the last 4 weeks) | slowly | everywhere |
| Reader | closeness (me, followed, followed by one I follow, other), engagement near me (interactions weighted by who made them), affinity (my reactions and replies to the author) | per reader | the live app only |
| Time | recency (age within the slice), active now (latest interaction) | always | recency everywhere; active now live only |

There are no likes: reactions are the one kind (an archive's `like` records count as
reactions). Counts come only from signed records held, and never the post's own author's.
Mutes, moderation labels and hard choices of kind are filters, not axes: a negative weight can
be outweighed, a filter can't.

**Binary axes mix cleanly.** With mid-rank percentiles (ties take the middle of their range),
"has it" and "hasn't" are always exactly 0.5 apart, however common it is: weight w moves a post
by w/2.

### C.RK.3 Engagement settles: age-matched, then fixed

Total interactions mostly measure age. So an engagement axis compares a post with posts **at
the same age**: the reference holds each sample post's count at fixed ages (10 minutes, 1 hour,
6 hours, 1 day, 3 days, 7 days), and a post of age a is compared at the first of those ages at
or past a (a slightly conservative match). At 7 days the count used is the first week's, and it
never changes again: its **settled** value. Interactions after the first week still show on
the post; they don't move its rank.

### C.RK.4 The reference table

Percentiles are against a sample of the newest posts held (at most 400), one sorted list per
axis; for engagement one per age, each from the sample posts at least that old (so engagement at
a week is compared only with posts that have had a week). Mid-rank: `p(x) = (left(x) + right(x)) / 2n`.
An empty sample gives 0.5 everywhere, so the order falls back to time. In the live app it is
the posts the reader's store holds (their view of the network), rebuilt hourly. Published, it
would be a small file of quantiles with a version: the shared ruler, so an app given the same
records and table computes the same scores as the site.

### C.RK.5 Score and variety

`score = Σ w·p`, ties broken by time (newer first). Then within a slice, each further post by
an author already placed higher loses 0.1 × Σ|w| (picked greedily), so one prolific account
can't fill the slice. Recency's percentile is within the slice.

### C.RK.6 Stored lists and merging (built: C.RK.10, C.RK.11)

The top N of a period is always within the merged top N of its parts (if N posts of a month
beat a post, they beat it for the year too), so periods merge exactly with a heap in
O(N log k). Days merge into months, months into years; weeks don't nest in months, so a week
(or any range: whole years, whole months and leftover days, at most about 60 pieces) is
merged from days on demand.

**What is stored, and what must match for a merge.**

- **Raw settled values are the truth.** Per post, the fixed and settled engagement values are
  small integers that never change after a week. They carry no calibration, so any table and
  any weights can be applied later.
- **Percentiles are never stored as truth**: they depend on the table, which changes.
- **A sorted list is a cache stamped with (weights, table version).** Only lists with the same
  stamp merge. A per-axis monotone change (a new table) can reorder a weighted sum, so a new
  table means rescoring from raw values, not re-sorting old lists.
- **So per period, store raw values for all its posts, not a top N.** A month is a few hundred
  posts at about 50 bytes each; a year about 100 KB. Any weights (a reader's own, in site.js)
  then work over any range by scoring and selecting. Pre-sorted top-N lists are only a cache
  for the writer's own weights (their baked month and year pages), stamped as above.
- **A site's table is the day's** (C.RK.10): every page is scored against it, and a page whose
  order it doesn't change renders the same bytes, so nothing more is published for it. Freezing
  closed periods turned out not to be needed.

### C.RK.7 Where each part runs

| | Live app | Writer's baked pages | site.js |
|---|---|---|---|
| Axes | all | all but reader axes | all but reader axes |
| Reference | the reader's store, hourly | the writer's own posts, the day's, published with a version | the published one |
| Weights | the reader's (device) | the writer's (a public record, as `SITE`) | the writer's, or the reader's |

### C.RK.8 Presets

| Preset | Weights |
|---|---|
| Latest | none: date order |
| Best of | reactions .8, discussion .6, amplification .4, recency .2 |
| Close circle | closeness .8, near me .8, affinity .4, recency .3 |
| Long reads | length .9, article .5, discussion .3 |
| Quiet voices | posting rate −.8, reactions .3, discussion .3, recency .2 |

### C.RK.9 Built (step one)

- `microblog/rank.py`: the axes, raw values from the store's indexes, the reference table,
  mid-rank percentiles, scoring and the same-author step. Built axes: recency, length, images,
  article, starts a thread, author's emphasis, reactions, discussion, reposts and quotes,
  engagement near me, posting rate, closeness, affinity. Not yet: outside reach (webmentions),
  active now. A repost is ranked by the post it shares (its closeness and rate: the reposter's).
- Home (`App.view(["home"])`) ranks each page (the slice is the page) by the reader's choice,
  kept on the device (`App.home_order`); paging is unchanged.
- Everyone, from the server's directory (`Directory.everyone`), is paged the same way and ranks
  each page by the reader's own preset (`App.everyone_order`). The directory's store holds
  every site here, the reader's included, so the reader axes are computed for the
  signed-in reader: `App.ranked(…, reader=(identity, follows))`. A reference table is kept for
  each of up to 16 readers. Everyone from an aggregator's query service stays newest first,
  since its posts aren't held, and has no order menu.
- The web front end: the presets above Home, and a weight per axis under Settings › Posts.

Next: settled raw values per period as files, stamped top-N lists, month and year pages for a
writer's weights, and site.js scoring over periods.

### C.RK.10 Built (step two): a writer's Top pages

- **Weights** are public, in the SITE record beside `articles_in_posts`: `"rank": {axis:
  thousandths}` over the site axes only (`rank.SITE_AXES`: the fixed ones and reactions,
  discussion, reposts and quotes). Not recency: a period is the slice, and a slice-relative axis
  wouldn't merge across periods. No weights: no Top. Settings › Posts › Top sets them.
- **Raw values** (`microblog.rank-raw@1`, per post): the fixed values and each engagement value
  at each age, whole numbers counted from the records held, so the rule depends on them and not
  on the time. `rank/YYYY-MM.json` holds every post of the month (path, created, values).
- **The table** (config `microblog.rank_table`, published as `rank/table.json`) is made once a day
  by the App, from the writer's newest posts made before the day began and what was done with them
  before then. Every device holding the same records makes the same table, so a phone and a
  laptop publish the same pages. A post newer than the table has no engagement percentile yet
  (0.5) until the next day's.
- **Lists** (`microblog.top-list@1`): a month's is scored from its raw values; a year's is its
  months' lists merged (`rank.merge_top`), exact because all are under one table and one set of
  weights. Scores are kept in millionths (rule outputs hold no floats).
- **Pages**: `top.html` (each year and its months), `top/YYYY.html` (30), `top/YYYY-MM.html`
  (20), and a Top tab in the header. A shallow device routes a post's change, or a change in its
  engagement, to its month's files; a new table re-renders every Top file.
- The site's manifest and prefs gained Top, so their older memos are upgraded (`eng.upgrade`):
  a revision alone keeps an old memo until its inputs change.

### C.RK.11 Built (step three): a reader's own order, in site.js

- A Top page says what it's made from: `data-rank` (its months' `rank/YYYY-MM.json`), `data-n`
  (how many it shows) and `data-weights` (the writer's, in thousandths).
- site.js adds "Your order" there: a weight per site axis, starting from the writer's. It
  scores every post of the period from the raw values against `rank/table.json`, as
  `rank.site_score` does (a test runs both and compares), and shows the best n. Cards the page
  already has are reused; the others come from each post's own page: its card as a list shows
  it (a card a list collapses, as an article, is kept there in a `<template class=summary>`;
  otherwise the focus card), and its reply tree cut to a list's (`FEED_WIDTH` newest a level, `FEED_DEPTH` levels, with the same
  "more replies" and "Continue this thread" links). Its feed page would hold the thread ready
  cut, but which page that is moves with content-defined boundaries, so a month's raw values
  would have to follow posts in other months.
- The weights stay in this browser (localStorage) and apply on every Top page it opens;
  "The writer's" forgets them. Nothing is sent anywhere.

## C.N — Handles: names for an identity, checked both ways (built, 2026-12-21)

The identity ID stays the only thing records point at. A handle is a short name for it
(`coulomb/handles.py`):

- `alice@host`: a server's name for a site on it. `GET https://host/.well-known/coulomb-handle?name=alice`
  answers `{"id": "c1i…", "locations": [site URLs]}` (`Host.handle_answer`).
- `alice.example`: a domain of one's own. The same file at `https://alice.example/.well-known/coulomb-handle`;
  a static file works, since the query is ignored.

A handle counts only if the identity's signed authority lists it too. That's the optional
`"handles": [text, ...]` field, at most 8, with the preferred one first. Verifiers that
predate it ignore it, and the signature covers it. So a server or domain can't claim someone
who didn't claim it back. Handles are kept in lowercase ASCII, with other scripts' domains as
`xn--`.

**Server accounts.** A hosted account gets `name@host` at signup, after a rename (the old
name's handle goes) and after moving in. In each of those cases it becomes the preferred
one. An account from before handles gets it at its next sign-in, added last.
Settings → Profile → Names lists the handles with whether each checks out. It can add a
domain (and shows the file the domain needs), prefer one, remove one, or check again.

**Mentions.** `@name`, `@name@host` and `@domain` in text, and `[text](@handle)` with the
author's own text. `handles: {handle: identity}` records what the author's app meant, as
before. Resolution tries the people the app knows first. On a server, that includes its
own sites as `name` and `name@host`, so those need no fetch. A server handle or a domain
that none of them answers to is then looked up. Readers' versions that predate the new
handle form show it as plain text.

**Lookups name arbitrary domains, so they're kept small.** The server's fetch
(`limited_fetch`):

- answers its own addresses in-process;
- reaches others only over https to public addresses, checked on the connection, with
  no redirects;
- takes at most 16 KB for an answer and 1 MB for an identity file, waits at most 5 s,
  and makes at most 6 requests per lookup.

A text gets at most 8 lookups, failures included. Answers are remembered for an hour and
failures for 10 minutes (`Checker`, shared by the server's threads). The compose Preview
doesn't look up a handle still being typed at the end of the draft.

**Look-alikes.** `shown(handle)`:

- An internationalized domain is shown in its own letters only if each label is in one
  script that doesn't imitate Latin (Cyrillic, Greek and similar do), and it doesn't read
  as a handle already known. Otherwise it's shown as `xn--`, flagged.
- `odd(text)` flags text that mixes scripts, or reads as a known name without being it.
  "Reads as" uses `skeleton`: case and accents folded, plus a small table of common
  confusables, not all of UTS #39.
- A flagged mention is drawn with a wavy underline.
- `[text](@handle)` shows its handle on hover. When the text itself reads as a handle
  that isn't the real one (`[@alice](@mallory)`), the real one is shown beside it.

### C.N.1 Petnames and the short ID tag (built, 2026-12-27)

**Petnames.** What I call someone is mine alone: a `coulomb.petname@1` record (`{"who", "name"}`,
at most 64 characters, one line) sealed in the own box, so every device of mine has it and
nobody else can read it (`coulomb/petnames.py`). Two of mine can't read the same, and I can't
name myself. It's set from a person's page in every part (social, gallery, chat's info page:
"You call them", with "Their name" beside it once set), and cleared by saving it empty.

**Where it shows.** `App.shown(iid, name)` is what the app shows me for someone: my petname for
them, else their name. Every part's names for people go through it: the microblog's
`shown_name` and `stranger_name` (cards, threads, profiles, notifications, circles' and squares'
posts, the people I follow), chat's (the list of chats, messages, reactions, replies, notices,
group and room members), the gallery's (pictures, comments, its person pages), the people list,
and what @ offers while writing. What another reader drew for me (the server's directory:
someone's page, a thread, Everyone) is named as I'd name it (`with_mine`). It's never in what's
published: the site's pages are drawn from people's own names, and a mention inserts their own
name. A server's directory, which nobody reads as theirs, has `personal` off: no petnames, no tags.

**The short ID tag.** A name shown for someone is followed by their `short_id` when it reads as
someone else's I know (`handles.skeleton`: case, accents and common look-alikes folded), or when
it mixes scripts. "Someone I know" is whoever I follow, have a conversation with (chat's
`known_people`) or have a petname for, by that and by their own name, and me. So a stranger
who calls themselves after a friend, by the friend's own name or by mine for them, is shown
tagged; two people I follow who share a name are both tagged; a petname is never tagged.

**Left for later:**
- safety words;
- devices other than a server's: no network lookups yet, so mentions by handle there go
  through the people the app knows only.

## C.SQ — Squares: open communities beside circles (built, 2026-12-26)

**What it is.** A circle is a closed community; a **square** is an open one, the coulomb way to
have something like a subreddit. Anyone can read a square, anyone who joins can post in it,
and its team keeps it. It isn't a new projection: a square is a public room (C.O) whose
`chat.room@1` says `"square": true`, so it has a room's owner, sequencer, list, address and
chat, and its posts are the microblog's.

**Posts in a square.** A post, an article or a reaction in a square is the microblog's ordinary
public record with a `room` link to the square (`App.post(..., square=room)`,
`App.article(..., square=)`; a reply to a square's post, and a reaction or like of one, is in
its square). It's on its author's site like any post. The square's readers read it as they
read the room: for a joined room, chat reads whatever its people link to it, and the author's
device points the room's sequencer at it after publishing (chat's `Rooms.note`, found among the
app's parts when needed: the microblog doesn't import chat). An
edit or a delete is pointed at again.

- **Feed:** `App.view(["square", room(, start)])`, its threads newest first, cut by time like
  Home's pages, from an engine of the microblog's own (`microblog.squares`, map `mb.sq`, its
  work sealed like the circles' feeds'). Replies are the microblog's, so a post's page, counts
  and notifications are as for any post.
- **Home** shows the people I follow: a square's posts by people I don't follow stay in it.
- A square's card says so (`card["square"]`: its id, its name, whether I'm on its team, whether
  the team hid it).

**The team grows by itself** (`coulomb.standing`, used by every room, in public and in circles):

| Record | Counts from | Effect |
|---|---|---|
| `chat.mod@1` `{location, ?admin}`, link `chat-mod` | a moderator (an `admin` naming: an owner or admin) | a moderator (an admin) while whoever named them counts |
| `chat.unmod@1`, link `chat-unmod` | an admin (against an admin: an owner) | off the team, whoever named them |
| `chat.ban@1`, link `chat-ban` | a moderator against someone off the team; an admin against a moderator; an owner against an admin | banned, and off the team |
| `chat.hide@1`, link `chat-hide` | a moderator | hidden for everyone; only whoever hid it shows it again |

The owners are a room's owner (a circle's admins, for a circle's rooms) and can't be taken
off or banned. Taking someone off the team takes off whoever only they named. Undoing one's own
naming is deleting it. An app from before reads an admin as a moderator and doesn't read an
unmod.

**What the team decides applies wherever a square's posts show.** `mb.square@1` (the public
engine's) works out a square's standing from the moderation records held; what it hid and what
its banned wrote is left out of the square's feed, of a post's replies (`microblog.replies@1`,
so on my site's pages too), of reaction counts and of notifications. The team sees what it hid
in the feed, marked.

**Circles get the same** (Matthew's rule: circles are treated as public posts are). A circle's
team is its admins and the moderators they and theirs name in its chat (its default room's
records, sealed in the circle). The team hides a post or a reply in the circle's feed for every
member (`CirclePosts.hide`: a `chat.hide@1` sealed in the circle, linked to the circle's default
room); what it hid, or what someone it banned wrote, is left out of every member's feed,
threads and notifications, and the team sees it, marked. Removing someone from a circle is still
the circle's own act (C.C.4).

**The web app.** Circles and squares are both **spaces**: the rail lists them together (a
square's icon has square corners and an open middle), and `/app/spaces` lists every circle and
square I'm in, circle invitations, the squares my server's sequencer lists, and forms to make a
square or join one by its address. A square's space has its Feed (`/app/square/<id>`, with the
composer), its Chat (the room's page) and its People (`/app/square/<id>/people`: its address,
its team with naming and taking off, the people in it, the banned). The team's cards have
"Hide for everyone" and "Ban"; a circle's team's, "Hide for everyone". A square's chat isn't
listed among the account's chats: it's in the square.

**With no sequencer** (a static host) a square is a room with no sequencer: read from its
people's sites, and posting takes being added by someone in it.

**A square has what a circle has** (Matthew's rule: squares and circles get every projection
there is). Its space's menu is Feed, Chat, Gallery and People, arranged with a circle's (one
order for every space, Settings › App › Menu). Its feed has a tag's posts
(`["square", room, "tag", t]`, where a square post's #tags lead) and its articles
(`["square", room, "articles"]`), as a circle's. Its **gallery**: a picture post put in a square
(`Gallery.post(..., square=room)`) is the gallery's public record with a `room` link, and comments
on it and reactions to it carry the link too, so the square's readers read them as they read its
posts (no change to reading: a room's people are read whatever they link to it); posting,
commenting and reacting in it take joining, and it's pointed at its sequencer as a post is. Its
pictures (`Gallery.feed(square=room)`, `/app/gallery/square/<id>`) are everyone's in it held,
newest first; what its team hid, and what its banned posted or commented, is left out there, in
Home and on a picture's page (`coulomb.standing.square_standing`, the microblog's mb.square@1 and
the gallery's both), and its team sees what it hid, marked, with the team's buttons on pictures
and comments. On a site that shows the square, `gallery/sq/<room>.html` has its newest 60
picture posts, and its months and their parts as its feed's pages have (below; parts of 60)
(the gallery engine's index `gallery.sq`), linked from the square's page
(Pictures) and from a picture post's own page; others' pictures show there where the browser may
load them (the site's own origin: one server's sites, one bucket), else as a tile with its
caption, linked to it on their site, whose location the microblog's upkeep notes for everyone in
the squares a site shows.

**Squares work with no app** (Matthew's rule: a square must work in static-only flows). A site
can give a square pages of its own (`App.show_square`, config `microblog.squares.shown`; my own
squares from when they're made, anyone in one from its People page): its newest threads at
`sq/<room>.html`, each month's at `sq/<room>/<YYYY-MM>.html`, and `squares.html` with a Squares
tab. Nothing is cut off: a month of more than 100 threads goes on in parts, counted from its
start (`sq/<room>/<YYYY-MM>-<i>.html`, the i-th 100; `views.month_parts`), so a part once full
never changes and a new thread redraws only the month's newest part (its page, 1..100). A page shows the square's about, its address (to join it in an app) and its threads with
their replies, from the public engine's index of what the site's account holds (`mb.sq.site`),
leaving out what its team hid and what its banned wrote (`mb.square@1`), as the app does. A post
in a square says so on every site's pages, linked to the square's page there if that site shows
it, else on its owner's site (whose location a reader notes: `upkeep`).

**Looking without joining.** A square's link (a post's, `?at=<owner's site>`, or its address)
reads it on this device as if joined (`Rooms.peek`, kept in `chat.rooms.peeking`: this device's
alone, never told to the sequencer): from its sequencer's newest 200 pointers, or its people's
sites. It's read (`Rooms.reading`: joined ∪ looked at) until it's joined, or for a week after
it was last looked at; at most 20 at once. Its page shows a Join button where the composer
would be; posting, replying and reacting in it take joining.

**+name** (`coulomb.square_refs`) names a square as @handle names a person: `+gardening`, or
`[text](+gardening)` to show its own text. A name is the square's name's letters and digits,
lowercased (`+Book-Club` is the square "Book Club"); it starts with a letter and doesn't follow
a word character, `+`, `@` or `/` (so `C++`, `+1` and `a+b` are left alone). When a text is
written, a name means the one square the writer's app knows that answers to it (those it's in
or looking at, and those its sequencer lists; two answering to one: neither), and the record
keeps what it meant: `"squares": {name: [room, owner's site]}` (at most 10); an edit keeps
what a name meant. Every part does this alike (posts, articles, chat messages in DMs, groups,
circles and rooms, gallery captions and comments). It's drawn as a link where the record says
what it meant: on sites, to the square's page there if that site shows it, else on its owner's
site; in the app, to the square (looked at from its owner's site if I'm not in it). Compose
boxes suggest squares as `+` is typed (`POST /app/mentions`, `q=+…`), and Preview links them.

