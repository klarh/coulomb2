# Coulomb: Authenticated Synchronization and Incremental Derivation
**Implementation-oriented working design · v0.8 · November 2026**  
**Status:** architectural decisions and prototype guidance, not a frozen binary protocol.  
**Replaces:** v0.7 as the intended implementation baseline. Markdown only.

## 0. Purpose and thesis

Coulomb is a **decentralized, static-hostable, hash-labeled synchronization and incremental build platform**. Identities authorize independently publishing device writers. Writers append signed commits introducing object and operation references. Repositories explicitly choose external sources to incorporate and retain the original sources' provenance. Authorized builders publish signed current-state checkpoints and derived indexes, so clients can selectively synchronize content *without downloading every intermediate commit*. A single incremental engine derives archive maps, indexes, delta packs, feeds, HTML, and other views.

> **Authenticate publication; synchronize selected state; derive everything else.**

Microblogging is the initial use case, but the core should also support discussions attached to URLs, bookmarks, photos, notifications, arbitrary records, and other applications. A static HTTP repository is a complete Stage 0 deployment; push services, mirrors, grouped transfers, and remote query services are optional accelerators.

### Scope and non-goals

**Required goals:**
- Persistent identities independent of everyday signing devices, recoverable after device loss/compromise.
- A current identity envelope that can be verified from **one fetch with fixed-depth cryptographic checks** against an already-known identity ID; no linear replay of authority history.
- Independent device-writer logs and no global consensus or per-post multi-device coordination.
- Owner-scoped, hash-algorithm-qualified stable IDs and one deterministic CBOR structured format.
- Selective, verifiable pulls of current content, including a subset of another user's replies.
- Explicit, non-transitive source subscriptions; retain origin identity and proofs when importing/mirroring.
- Authenticated tombstones and best-effort **real payload deletion**, without changing stable object IDs.
- One incremental build system; query-shaped invalidations, retractions, and strict no-op outputs.
- Static-site output, derived delta/index packs, optional hosted acceleration.

**Not goals:** global discovery of all users/repositories, global consensus, mandatory SQL/CRDT framework, a standard execution language for third-party build rules, obligatory retrieval of all referenced parents, permanent historical payload storage, cryptographic proof that an unseen newer identity state does not exist, or forcing external mirrors to erase data.

### Canonical versus derived

```
identity genesis + signed current authority
                |
         independent writers
                |
       signed commits (refs only)
                |
    authenticated introduced facts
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

**Security boundary:** commits authenticate introduced operations; an authorized *checkpoint signer* additionally asserts the covered writer frontier and current archive/index root. A selective client accepting a signed checkpoint trusts the designated publisher's coverage/completeness assertion, rather than independently replaying the writer history. A Merkle proof proves membership in the *signed root*, not by itself the honest computation of that root.

## 1. The four conceptual operations

```python
authorize(identity, authority_update)       # keys, writers, locations, policy
commit(writer, introduced_object_ids)       # immutable signed per-writer introduction
sync(source, selection, known_state)         # verify changed/selected source state
derive(rule, inputs, previous_state=None)   # indexes, packs, heads, pages
```

These are not mandatory network RPCs. `authorize`, `commit`, and `derive` can be local publication operations; static HTTP suffices for `sync`. Object stores, index representations, and packaging are implementation details except where interoperable verification requires a format.

There are only a few *trust-bearing* structures: **identity authority**, **signed writer commits**, and **signed current-state checkpoints**. Source policies and all application views are derived/locally chosen.

## 2. Canonical encoding, IDs, and hashing

Structured protocol data uses **restricted deterministic CBOR**. Initial logical types: maps with text keys, lists, byte strings, text strings, integers, booleans, and null. Reject duplicate keys, indefinite lengths, noncanonical integer/map encodings, arbitrary tags, and initially floats/NaNs. JSON may be printed for debugging but is **not a protocol format**. Opaque blobs/media can be raw bytes.

Algorithms are explicitly tagged; verifiers reject unsupported algorithms. Start with one mandatory hash and signature algorithm, and reserve a registry for migration. Hash identity/ownership and type are covered by unambiguous domain-separated framing, rather than fragile concatenation.

Conceptually:

```python
IdentityId = (genesis_hash_algorithm, H("identity-genesis", canonical_cbor(genesis)))
ObjectId   = (owner_identity_id, algorithm, digest)
digest     = H("owned-object" || encoded_owner || encoded_role || original_payload_bytes)
```

The precise encoding of domain, owner, and role is a v1 wire-spec task. The identity hash algorithm is fixed for that identity; ordinary object hashes can evolve independently. A nonce inside a post can distinguish two intentional posts with otherwise identical content.

**Crucial distinction:** an ID is originally *derived* from object bytes, but is subsequently a **stable name**. Deletion does not require storing those bytes forever. The current signed archive map, not merely the ID, authenticates whether the object is live, updated, deleted, or unavailable.

## 3. Identity and constant-depth verification

An immutable `IdentityGenesis` holds a nonce, recovery public keys/threshold, initial controller, and initial signed canonical URLs. Its algorithm-qualified digest names the identity. Recovery keys are higher-trust and normally offline; the controller is replaceable; device-writer keys are independent.

A known canonical URL serves a self-contained envelope such as:

```python
CurrentIdentityEnvelope = {
    "genesis": IdentityGenesis,
    "controller_certificate": {
        "identity": IdentityId,
        "generation": 3,
        "controller_key": b"...",
        "recovery_signatures": [...],
    },
    "authority_state": {
        "identity": IdentityId,
        "generation": 3,
        "revision": 17,
        "canonical_locations": [...],
        "writers": {writer_id: grant_or_revocation, ...},
        "checkpoint_publishers": {publisher_id: grant, ...},
        "controller_signature": b"...",
    },
}
```

Given an expected `IdentityId`, verification is: hash embedded genesis and compare; validate recovery-threshold signatures on the *current controller* certificate; validate controller signature on current authority; validate generation/identity/URLs and monotonic local observations. This is **constant-depth in the number of historical authority changes**. The fetched envelope may grow with active writers and URLs: no claim of constant literal byte size.

A newly encountered URL can supply a self-consistent identity, but the client needs an externally trusted identity binding or deliberate trust-on-first-use to know *whose* identity it is. A current `identity.cbor` signature does not prove it is globally latest: an untrusted host can replay an old correctly signed state. Remember `(generation, revision)` and earlier heads, optionally cross-check multiple canonical URLs/witnesses. An identity ID alone does not discover a new canonical URL if all former locations disappear.

Recovery authorization directly certifies a new controller generation, preserving fixed verification depth. Keep *recovery-policy/key rotation* as an explicit later extension; do not casually introduce arbitrary-length recovery delegation chains.

**Authority policy:** controller grants devices independent signing keys, capabilities, and hosting-independent writer IDs; it can revoke one through an **exact terminal accepted commit**. Current authority can separately grant a builder permission to sign specific checkpoint scopes (e.g. `mine`). Conflicting same-generation authority revisions or writer forks are not silently merged; freeze and require higher-authority resolution.

## 4. Per-device commits and application operations

Each authorized writer has a separate signed append-only sequence:

```python
Commit = {
    "type": "coulomb.commit",
    "owner": IdentityId,
    "writer_id": WriterId,
    "seq": 42,
    "prev": CommitRef_or_null,
    "added": [ObjectId, ...],
    "signature": b"...",
}
```

The signature covers the canonical commit body (without its signature) with a dedicated domain; the commit's own ref hashes the full signed commit. Commits introduce *references only*, not complete repository snapshots or embedded large payloads. Their `prev` and `seq` order events **within the writer**, not across all devices. Distinct writers merge by union of accepted introductions.

Create/edit/delete are separate **introduced application operation objects**, which should reference payload objects instead of embedding bytes that must later be erased. For example:

```
Create(post_id, payload_ref)
Edit(post_id, replacement_payload_ref)
Delete(post_id)
```

The current-state derivation interprets these. A stolen writer may sign two conflicting successors; this is **fork/equivocation**, not a normal branch to merge automatically. Controller recovery accepts a precise branch/terminal commit or retires the writer. Historical acceptance uses writer ancestry and authority, never a post's claimed timestamp.

For simple conflicting same-owner edits, default to deterministic application precedence:

```python
precedence = (record_timestamp, writer_id, operation_id)
```

This is a display/state convention, **not cryptographic authorization or causal order**; clocks can drift or be manipulated. Applications needing stronger ordering can override it. **Deletion is terminal by default** for a stable ID: a late or future-timestamped edit cannot resurrect erased content. Reposting creates a new ID. Shared cross-owner mutable state and CRDT semantics remain application-defined.

## 5. Stable IDs, tombstones, archive roots, and physical deletion

Do **not** require a literally immutable content-addressed filesystem. Consider:

```
Stable ID: alice/sha256/abc14ef...
At creation: original post bytes, checked against original digest
After deletion: null / tombstone at the same address
```

Returning `null` under `abc14ef` cannot itself satisfy a hash check against the original content. It is valid **only when a current signed checkpoint's authenticated archive mapping says that this ID is deleted**.

Represent current state as a deterministic map:

```python
ArchiveEntry = (
    {"status": "live", "current_value_digest": ..., "last_op": ...}
    # or:
    {"status": "deleted", "value": None, "delete_op": ...}
)
Archive: ObjectId -> ArchiveEntry
archive_root = H(authenticated_sorted_mapping(Archive))
```

Changing an entry to `deleted` changes the **archive root** even though the object ID stays the same. The root is part of a signed current-state checkpoint. Edits may change current value while retaining the entity's ID; validate edited payload bytes against the *new committed value digest*, not the original ID digest.

A fetch result must distinguish:
- **Live:** authenticated entry and available payload, verifying current digest.
- **Deleted:** authenticated tombstone entry with an authorized current root/proof.
- **Unavailable:** missing bytes, HTTP error, or failed proof. **Never infer deletion from a bare 404/null.**
- **Unknown:** ID absent from a verified scope, requiring a nonmembership/coverage claim where relevant.

The owner should actually remove original/superseded bytes from owner-controlled object URLs, generated HTML, pack files, indexes containing plaintext, and caches where feasible, **after** publishing reachable replacement tombstones/checkpoints. Immutable packs that include erased payloads must be discarded/repacked, not mutated under an unchanged pack digest. Historical commits can remain verifiable without their referenced deleted payload bytes because commits sign *references*, not embedded plaintext.

**Consequences:** complete replay of every past application state may be impossible after erasure. Cold-start/selective clients use authenticated current checkpoints. A mirror or previously synchronized client may retain old content or ignore deletion; Coulomb cannot force global erasure. Old hashes/URLs may remain known even if their payload bytes are gone. Mutable per-ID lookups must use different caching policy from immutable checkpoint/pack artifact URLs.

## 6. Named heads and signatures

Do not mandate a rigid list of head kinds. Standard name conventions:

- **`mine`** — owner's own currently accepted writer publications only.
- **`full`** — own publications plus explicitly incorporated external sources, under a stated rule/policy.
- Other views — `replies-to-me`, `by-time`, `discussion-by-url`, etc., application-defined.

A published head should separate **what input was covered** from **what output resulted**:

```python
ViewHead = {
    "name": "mine",
    "owner": IdentityId,
    "authority_ref": CurrentAuthorityRef,
    "rule_id": "coulomb.current-owned@1",
    "input_frontier": {writer_id: commit_ref, ...},
    "source_frontiers": {},                    # nonempty for imported views
    "output_root": AuthenticatedArchiveOrIndexRoot,
    "output_schema": "coulomb.archive-map@1",
    "checkpoint_seq": 73,
    "signer": AuthorizedCheckpointPublisherId,
    "signature": b"...",
}
```

A checkpoint's signature binds identity, rule/version, declared coverage, output root, signer, and signature/hash algorithm choices. The signer needs a scope-appropriate authorization under current identity authority. `checkpoint_seq`/last-seen refs assist rollback detection; they don't establish global real-time freshness.

A lightweight aggregate **frontier fingerprint** can be computed from sorted accepted writer heads plus authority ref:

```
frontier_hash = H(canonical_cbor(authority_ref, sorted_writer_frontier))
```

But this hash means *same advertised writer tips*, not *same interpreted current values*. The **archive/output root** authenticates the current live/tombstone mapping. Advancing a frontier with irrelevant records can leave the output root unchanged.

`mine` checkpoint signer attests its current archive/index was correctly derived through its stated accepted writer frontier. This is a delegation of *completeness and projection correctness*, not an automatic property of signatures on individual commits. An auditing replica can verify by replaying retained history; a selective client deliberately relies on the authorized checkpoint signer.

`full` may be signed by Alice's builder over Alice's locally incorporated material. It authenticates that *Alice's repository contains that view*, **not that Alice authored Bob's imported posts**. Preserve Bob's original ID plus Bob's identity/checkpoint/membership evidence. Verifying Bob's *currently accepted* author state may require refreshing Bob's own identity envelope, but following a Bob-to-Carol reference never automatically requires Carol's latest data.

The published `mine` checkpoint may lag a newly advanced independent writer head. Coverage must say so. A builder should not pretend all independently published writers are included without checking.

## 7. Selective and bulk synchronization

Coulomb needs two complementary sync paths:

**History catch-up.** For a replica that tracks a writer, fetch missing commits or compact derived commit-range packs. Verify signer, chain links, ancestry, grants, and introduced refs. Packs reduce HTTP requests but carry no new authority; faulty packs are rejected or bypassed.

**Selective current-state sync.** A client may want **only Bob's replies to Alice's posts**. Bob's checkpoint publisher signs a current archive root and a suitable authenticated `reply_to` index root, declaring coverage. Alice checks Bob's current identity, the checkpoint-signer grant, the checkpoint signature, and the requested range proof. She fetches only matching entries/payloads (and tombstones/retractions), **not all unrelated commit metadata**.

The second path requires actual query support from the publisher. A signed **object membership proof** shows that one entry belongs to a committed map. To establish *all* replies to a subject, the publisher must expose a checkpointed key-range index with coverage/boundary proof (or a clearly scoped publisher attestation). A random HTTP search result is not independently complete. Signatures authenticate the **publisher's claim** that the index correctly represents the covered writer state; they cannot force an authorized but dishonest builder to include everything.

A minimal protocol for one selective pull:

1. Fetch known Bob canonical URL's self-contained identity envelope; check expected ID.
2. Fetch and validate Bob's current signed `mine` checkpoint, its signer grant, rule and covered writer frontier.
3. Compare local known checkpoint/output root with the advertised query-view root.
4. Fetch matching index chunks, inclusion/range evidence, and referenced live payloads; chunks may be combined into packs or HTTP range fetches.
5. Verify index proof against signed root, owner scope, current value digests, and tombstone entries.
6. Commit new verified local source state atomically and trigger affected derivations.

If a suitable index/proof is absent, explicitly fall back to more history, a larger snapshot, an application-level lower-trust result, or an incomplete-state indication. Do **not** claim all arbitrary predicates can be selected efficiently without indexes.

### Deltas and packs are ordinary derivations

The same builder produces `old_root -> new_root` **logical changes**: added values, updated values, tombstones/retractions, and enough proof to authenticate against the new signed checkpoint. Batch changes into immutable packs/chunks, using stable content-defined partitions or writer sequence ranges as convenient. A consumer whose prior state is unknown can fetch a snapshot instead. Neither a delta envelope nor a pack is a new authoritative log.

There are two useful partition orders:
- **Writer introduction/commit order** for catch-up and bulk transfer.
- **Query-key order** for selected ranges and derived indexes.

They do not need the same packing scheme. Physical compaction and obsolete-pack collection never change an object's original author.

## 8. Incorporating other repositories

Each app/user maintains a list of source identities/URLs and selection policies. Typical choices are `replies-to-my-posts`, `all-posts`, or `mirror-current-content`; these are **application-defined policies**, not hardcoded protocol modes. Higher-level APIs can group sources and transfer updates efficiently.

An incorporated object retains its original `(owner, algorithm, digest)` ID and sufficient origin evidence. Alice may republish it under a signed `full` view; her signature denotes inclusion/mirroring, **not authorship**.

Incorporation is **explicit, not automatically transitive**. If Bob replies to Carol, Alice may import Bob's reply without fetching Carol's current post, identity, all messages, or parents. Foreign references can remain unresolved; optional bounded/lazy fetch is a rendering/application choice. If Alice mirrors Bob, that does not mean she automatically mirrors every repository Bob follows.

The source-selection rules themselves are **versioned inputs to the derivation engine**, so changing `replies-only` to `all-posts` invalidates only affected downstream outputs. The source manager must choose what to fetch *before* those rules can evaluate; keep a small selection/fetch interface but avoid a separate general replication-policy engine.

## 9. One incremental build engine for all artifacts

Treat authenticated own facts, selected imported facts, source-policy changes, current archive states, and application config as **versioned inputs**. A derivation is:

```python
derive(rule_id, output_key, input_roots_and_frontiers, inputs)
    -> logical_value, dependencies
```

The engine records:
- Dependencies on **specific object/current-state entries**.
- **Query-shaped dependencies** such as `replies(subject=P)`, including currently empty results.
- Dependencies on rules/templates/config versions and source subscriptions.
- Dependencies on intermediate derived relations.

When a new reply appears, the formerly empty `replies(P)` query changes and the correct page rebuilds. When an object is deleted, the current-state relation retracts its old index entries, and only affected outputs rebuild. Edits also produce retractions/updates. This must work even though the writer logs are append-only.

**Default rule mode:** pure and deterministic. For identical authenticated logical inputs, source selections, and rule versions, derive identical output values irrespective of arrival order. Stateful owner-sequenced or custom-convergent rules may be opted into by applications; no universal CRDT machinery is required.

**Strict no-op invariant:** changing an unrelated source frontier must not rewrite or re-upload an artifact whose logical value is unchanged. Key output IDs by canonical contents and rules, memoize dependency fingerprints, compare actual output hashes, and omit filesystem writes when identical. A small head's coverage metadata may change even when its output root stays the same; that must not cascade to unchanged HTML.

The same engine should derive:
- Current archive map + authenticated root.
- App indexes such as `(event_time, object_id)` and `(subject_id, event_time, object_id)`.
- Small index deltas, immutable sorted chunks, optional recursively indexed blocks, compaction.
- Commit packs, selected-object packs, proof-carrying view deltas and lookup catalogs.
- `mine`, `full`, and arbitrary named output roots; a separately authorized checkpoint-signing action publishes authenticated roots.
- Static HTML pages, feeds, threads, author views, search caches.

**Locally stable pagination:** avoid globally shifting ordinal page membership on historical inserts. Prefer a pure content-defined local resynchronization algorithm over `(time, ID)` with stable anchor-based page names, optionally microchunks followed by bounded-window grouping to target ~10 items/page. Two independent Bernoulli anchor levels mathematically collapse to one and do *not* reduce final bucket-size variance. Measure boundaries, changed page count, size variation, and rebuild locality before freezing a pagination algorithm. Sticky assignment remains an optional app rule.

## 10. Static hosting lifecycle

Illustrative paths only:

```text
/.well-known/coulomb/identity.cbor
/coulomb/writers/<writer-id>/head.cbor
/coulomb/commits/<...>.cbor
/coulomb/objects/<owner>/<algorithm>/<digest>        # live payload OR tombstone
/coulomb/views/mine/head.cbor                         # signed current checkpoint
/coulomb/views/full/head.cbor                         # derived incorporated view
/coulomb/views/<view>/indexes/<...>                   # immutable proof-capable chunks
/coulomb/packs/<pack-id>                              # derived transfer artifacts
/posts/<stable-anchor>/index.html                     # derived static pages
```

Device/app handles Git/S3/HTTP/filesystem publishing and credentials. One device only updates **its own** writer head, avoiding multi-device clobbering of one shared mutable repo head.

Recommended staging:

1. Create and upload needed payloads and immutable operation/commit objects.
2. Advance only the author's device head pointer after its commit bytes are available.
3. An owner-controlled builder observes a consistent accepted writer/source frontier and derives changed views/indexes/packs.
4. Upload all new immutable artifacts and proofs first.
5. An authorized publisher signs an archive/checkpoint attesting its exact coverage; switch named head/pointer last.
6. After a valid tombstone checkpoint is available, remove erased bytes from owner-controlled object URLs and obsolete packs; publish replacement packs/catalogs as needed.
7. Clients treat reads across pointer changes as potentially inconsistent, retry missing artifacts, validate all proofs, and advance local verified state atomically.

For v1 assume one owner-designated checkpoint publisher for canonical `mine`; multiple competing site builders and coordination are optional future work. Builders may lag independently advanced writers; **advertise honest frontier coverage**. Stale cache-control rules for mutable stable-ID lookups differ from immutable pack/index artifact URLs.

Stage 1 notifications (SSE/WebSocket/WebSub/webhook) only hint at new heads. Stage 2 relays/mirrors accelerate bulk updates or queries while preserving origin proofs. None is required for correctness.

## 11. Four worked examples

### A. Bob replies; Alice pulls selectively

Bob's phone introduces `Bob/ReplyX` (a reply referencing `Alice/Post42`) through signed commit 81. Bob's builder updates its current archive and `reply_to` index, then signs checkpoint 82 covering the writer frontier. Alice has a subscription to Bob's replies to her posts. She verifies Bob's current identity and checkpoint signer, fetches an authenticated `reply_to=Alice/Post42` range and the matching payloads, then rebuilds just the affected Alice thread/page. She does **not** fetch Bob's first 80 commits or Carol's latest content even if `Bob/ReplyX` also references `Carol/OtherReply`.

### B. Bob deletes the reply

Bob introduces an operation `Delete(Bob/ReplyX)` and his builder publishes a new signed archive checkpoint. `Bob/ReplyX` remains the stable ID, but its archive leaf is now `deleted/null` and the archive root changes. The `reply_to` index retracts the entry. Alice verifies the new tombstone/delta against Bob's signed checkpoint, removes the reply from her view, and may purge her locally held bytes. Bob overwrites his stable lookup with a tombstone and scrubs served plaintext and obsolete packs as feasible. A bare `null` or 404 alone would **not** have been accepted as proof of deletion.

### C. Independent writers; lagging builder

Bob's phone is at commit 53, laptop at 91; the most recent signed `mine` checkpoint covers phone 52/laptop 91. This is a valid, stale checkpoint. A client seeing phone head 53 may fetch the extra commit, wait for a newer checkpoint, or report its verified view as covered only through 52. The checkpoint must not assert that all live device writers are current merely because it has a valid signature.

### D. Alice mirrors Bob

Alice retains Bob's payloads, owner-scoped IDs, checkpoint evidence, and optionally retained commit metadata. She signs her `full` view and publishes a pack of imported content. Her signature shows **what Alice mirrors**, not that Bob's content was authored by Alice. Receivers who require proof of Bob's authorship verify Bob's own authority/checkpoint evidence.

## 12. Security and consistency invariants

1. **Stable ID:** namespace includes owner, algorithm, and original content-derived digest, with explicit domain separation.
2. **No URL-as-authorship:** an owner-looking address alone is not proof of authorized publication.
3. **Identity:** a current envelope directly verifies to immutable genesis in fixed depth; freshness remains a separate problem.
4. **Writer authenticity:** accepted signed commits follow authorized per-writer ancestry; forks are detected, not silently resolved; revocation may specify an exact accepted terminal commit.
5. **Current state:** only a current accepted signed archive root/proof establishes live, changed, or deleted status. Missing bytes are *unavailable*, not implicitly deleted.
6. **Selective origin claims:** a signed checkpoint attests to named scope, input frontier, derivation rule, and archive/index root. A selective client delegates completeness to its authorized publisher; membership proofs alone cannot independently audit that publisher's work.
7. **Imported provenance:** imported objects keep their actual origin. A local `full` signature is not an origin signature.
8. **Reference locality:** no automatic deep/transitive fetching of foreign references.
9. **Convergence:** equal accepted source inputs and pure rule versions produce equal logical derived values; different observed partial frontiers may differ.
10. **Deletion:** signed terminal tombstone changes current root, stable ID survives, original payload need not remain hosted. Mirrors/caches are outside guaranteed erasure.
11. **Local atomicity:** do not advance verified local frontiers until required objects/checkpoints/proofs are consistent.
12. **Strict no-op:** unchanged logical outputs retain byte-identical artifacts and are not needlessly rewritten or re-uploaded.
13. **Rollback limits:** returning clients detect regressions with remembered revisions/heads; first-contact global recency is not promised.
14. **No accidental encryption claims:** authenticated, content-addressed records do not provide confidentiality, forward secrecy, or metadata hiding.

## 13. Implementation modules and prototype plan

**Modules (logical boundaries, not mandated package names):**
- `codec/crypto`: canonical CBOR, hash/sig domains, algorithm registry, IDs.
- `identity`: genesis, one-fetch envelope verification, roles, revocation, controller recovery.
- `writer`: per-device signed commit chain, independent head publication, fork detection.
- `archive/checkpoint`: deterministic current live/deleted map, authenticated membership/range indexes, scoped signed named heads.
- `source/sync`: subscriptions, verified selective/full fetching, proof retention, unresolved refs, pack fallback.
- `derive`: versioned rules, indexed query dependencies, additions/retractions, output hashing, strict no-op.
- `publish`: static HTTP layout, staged pointer updates, tombstone erasure, pack regeneration.
- `apps`: microblog/discussion rendering and locally stable partitioning.

Suggested interface shapes:

```python
verify_identity(envelope, expected_id, last_seen=None) -> VerifiedAuthority
append_commit(writer, introduced_refs) -> CommitRef
verify_named_head(head, verified_authority) -> VerifiedHead
get_current(object_id, verified_head) -> Live | Deleted | Unavailable
sync_selected(source, selection, known_view_root) -> VerifiedChanges
derive(rule_id, output_key) -> ValueAndDependencies
publish_checkpoint(view_root, coverage, authorized_signer) -> SignedHead
```

Keep HTTP retrieval, cryptographic verification, application interpretation, and checkpoint signing separate. An arbitrary hostile byte stream should be testable without a network connection. Don't infer deletion or provenance from storage paths.

**Milestones:**

1. **M0: Wire kernel.** Finalize canonical CBOR and signature/hash framing. Tests for duplicate keys, noncanonical forms, wrong owner/domain, bad digest/signature, unknown algorithm.
2. **M1: Identity + writers.** Two identities, two devices each, controller recovery, independent signed commits and per-device heads, exact-commit revocation, fork detection. Tests include stale/conflicting identity authority.
3. **M2: Archive + deletion.** Derive live/tombstone map, sign `mine` checkpoint, verify membership and tombstone. Remove original bytes. Test archive-root change, stable ID, bare null rejection, no resurrection, and commits still verifiable after payload erasure.
4. **M3: Selective proof-carrying sync.** One authenticated `reply_to` range index, full coverage at a checkpoint, Bob-to-Alice replies-only pull with **no all-commit-metadata scan** and no recursive Carol fetch. Test omissions, invalid range boundaries, bad proofs, stale snapshots, and retraction.
5. **M4: Unified build.** Same dependency engine emits indexes, deltas/packs, named views, HTML. Test new match invalidating previously empty query, delete retracting view entries, changed source subscription, unchanged unrelated files byte-for-byte and not rewritten.
6. **M5: Performance.** Stable pagination/local rebucketing, immutable pack sizing, compaction, HTTP range, grouped source sync, optional push. Measure requests, bytes transferred, rebuild locality, size distribution, and deletion compaction cost.

**End-to-end acceptance:** Alice follows Bob for replies only; Bob publishes a reply with an unresolved Carol parent; Alice verifies it against Bob's current identity and signed selective checkpoint without fetching Carol or replaying Bob's full history; Bob deletes it; a proof-backed tombstone updates the same ID and archive root; Alice retracts it; only affected pages and transfer artifacts change; a cold-start client imports a verified current-state selection without complete historical payloads.

## 14. Settled versus remaining decisions

**Architecturally settled:**
- Identity genesis + current direct recovery-certified controller + independent device grants and exact-commit revocation.
- Independent signed introduction commits, no global source log.
- Stable owner-scoped IDs, restricted CBOR, hash agility, physical deletions authenticated by changing archive state, no mandated permanent content-addressed filesystem.
- Authenticated named heads (`mine`, `full`, extensible names), input frontier distinct from output root, current-state checkpoint signatures.
- Explicit non-transitive repository incorporation and original-source proofs.
- Selective sync via checkpointed index/delta, not mandatory replay of every commit.
- Deterministic tuple precedence for ordinary same-owner edits, deletion-wins default.
- Unified incremental derivation and no-op publication, static hosting first.

**Implementation-level decisions to make conservatively:**
- Exact CBOR subset, cryptographic framing and algorithm IDs.
- Threshold-signature encoding, authority-revision conflict representation, checkpoint-publisher grants.
- Smallest authenticated sorted map/range proof format; commit-range pack catalog and fallback HTTP URLs.
- Rule IDs, key collation and output equality detection.
- Canonical URL/pointer semantics and stale caching.
- Physical erase/pack GC policy for old published artifacts.
- Measured local pagination and pack partitioning.
- More elaborate key migration, global freshness witnessing, encrypted messaging, complex shared mutable state.

**Advice to implementing agent:** Start with the smallest verifiable `mine` checkpoint, one query index, one foreign import, and one signed deletion. Resist adding mandatory global Merkle histories, full replication of every followed account, custom distributed consensus, generic SQL/DSLs, or a global repository network. Performance optimizations must not change the core meaning of signatures, owner references, tombstones, and coverage.

---

## One-paragraph reference description

Coulomb is a decentralized, static-hostable, authenticated synchronization and derivation substrate. A stable identity directly authenticates its current authority against immutable genesis, and independently authorized devices publish signed append-only commits introducing owner-scoped object and operation IDs. An authorized checkpoint publisher attests to current archive/index roots and the exact writer frontier they cover, enabling verifiable selective synchronization without traversing all historical commits. Each repository explicitly chooses external sources and preserves their origin proofs without recursive fetching. Stable IDs can resolve to authenticated tombstones after owners erase content, changing the current archive hash without requiring permanent payload retention. A single incremental build engine derives named heads, indexes, packs, feeds, and static pages, invalidating only affected results and preserving strict no-op behavior for unchanged outputs.
