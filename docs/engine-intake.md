# Core Memory engine record intake (development contract)

The `memoriesql.engine-intake.v1` contract and migrations 0055 and 0056 let
the Core Memory engine deliver its records into memoriesQL. This is the first
slice of the engine work package, a development candidate after migration 0054
and not a published capability in `memoriesql==0.0.12`. Migration 0056 makes
delivery require reading and pages reads by an opaque cursor, so a deliverer or
reader learns nothing about records, scopes or tenants it may not read.

The engine turns source events into deterministic chunks and assigns each one
a type outcome: `assigned` (a governed type), `unassigned` (`no_fit`,
`insufficient_evidence` or `ambiguous`) or `pending` (`timeout`,
`provider_error`, `capacity`, `unsupported_input` or `no_classifier`). A chunk
delivered as pending later gets exactly one `type_decision` record. memoriesQL
keeps every record exactly as delivered and authors nothing: no bead,
statement, render, run, rationale, confidence or semantic task is created.

## Why engine chunks are not source units

PR-01 source units carry source-specific structure: a transcript observation
unit must be a whole turn, a document unit a segment, and so on. An engine chunk
is a uniform piece of an event that can split a turn. Writing chunks as turns
would invent turn boundaries, so engine records keep their own tables. A later
slice can expose them to the agent SQL surface as their own relation family.

## Authority

- Each engine scope is one enrolled exact source:
  `source_system = 'core-memory'`, `object_kind = 'engine_scope'`, no
  installation id, and the engine scope as `external_object_id`. Enrollment,
  grants and revocation are the existing
  [source enrollment](exact-source-enrollment.md) operations, so each engine
  scope has its own explicit access scope.
- The engine authenticates as a paired service (`background_service`) whose
  pairing grant lists the `engine.records.deliver` and `source.read`
  capabilities and the engine scopes' access scopes, with a `read` and `write`
  source grant on each. `engine.records.deliver` is also granted to
  `personal_owner`; no other role holds it.
- Delivering to an engine scope needs everything reading it needs:
  `engine.records.deliver` with a `write` grant inside its window, and
  `source.read` with a `read` grant inside its window, on the scope's source.
  Deliver-only engines are not supported. Every outcome about records already
  held therefore goes to a caller who may read them.
- Reading needs `source.read` and `read` on the engine scope's source.

## Delivery

`accept_engine_records_v1(request)` takes
`{"contract_version": 1, "expected_schema_version": 55, "records": [...]}` with
1–256 records (16 MiB at most) and answers one outcome per record, in order:

| Outcome | Meaning |
|---|---|
| `accepted` | Stored under a new shared-ledger receipt (`engine_record.accept.v1`, keyed by the engine scope's source id and `record_key`). |
| `already_accepted` | The identical record is already held. |
| `conflict` | A different record holds the key. The stored one is kept, first writer wins, and returned as `stored`. |
| `rejected` | Final for this record, with a reason: malformed, an unknown record kind or contract, a type that is not a current governed bead type, a catalog other than `memoriesql.bead_types`, text that does not match its hash or ranges, chunks that do not reproduce their event, or a second final type for one chunk. |
| `retryable` | The engine scope is not enrolled, or this credential may not both deliver to it and read it. These cases are one answer with one reason, given before any record of the scope is consulted or locked, so it never shows whether a scope exists. Every later record in the batch is answered the same, unread, because the engine resends from there in order. |

Each accepted chunk is checked against its SHA-256 and its byte and character
ranges. When the last chunk of an event arrives, the chunks in ordinal order
must be contiguous and reproduce the event's content hash; the event is then
recorded complete. All chunks of an event must carry the same event object.
A type is accepted only when its key and revision name a current authorable
bead type and the record's type catalog is `memoriesql.bead_types`. A pending
type can be decided once, later; a final type is never replaced.

Writers to one engine scope take turns: before it reads a record, a batch locks
each of its scopes that the caller may deliver to and read, in source order,
and never any other scope, whether or not it exists. A scope's records
therefore commit in acceptance order, and a reader's `next` cursor never passes
a record that commits later. A batch that waits more than 500 ms for a scope
is rolled back and re-run, at most four attempts in all
(`docs/verification/owned-transaction-retry.md`). Only after four such waits
plus backoff, about 2.35 s, does it fail busy (`55P03`) with nothing written,
and the engine resends it. No other intake lock is taken, so a record that
names another scope's record key or event id is only compared with it and
cannot hold that scope back.

Every accepted record writes one outbox event: `engine_chunk.accepted` or
`engine_type.decided`. No relay consumes them yet.

## Identity within an engine scope

Every record key, chunk id and event id is identified within its engine scope:
engine records, chunks, events, completions and type decisions are all keyed by
the scope's source as well. The engine derives these ids from event keys that
include the scope, so the same id in two scopes names two different things. A
writer allowed into one scope therefore cannot take another scope's keys
before that scope delivers them, and replays, conflicts, completions and late
types are judged within one scope only. Outbox payloads carry the scope's
`source_object_id`.

## Reads and vocabulary

`read_engine_records_v1` returns one engine scope's records in acceptance
order, paged by `after` and `limit` (at most 1,024). Each page's `next` is an
opaque cursor within that engine scope; pass it back as `after` to continue,
or omit `after` to start from the first record. It names the last record
returned within its scope and depends only on the scope's own records, so
other scopes' and tenants' deliveries never change a cursor or a page; no
global sequence is returned. A scope that is not enrolled or that the caller
may not read is `42501` whatever the cursor; a cursor that names no record of
a readable scope is `22023`. `engine_vocabulary_v1`
returns the current governed bead types as the engine's vocabulary
(`id = "memoriesql.bead_types"`, `types = [{key, rev, definition}]`); the engine
loads it rather than registering types of its own.

Since schema 60 the vocabulary has one `goal` in place of `goal_declaration`
and `goal_update`. A goal and the updates about it are one kind of statement;
how an update relates to its goal (it replaces, confirms or withdraws what was
said, or follows from it) is what the engine's judge records between the two
beads. The two old types have a revision 2 that is not authorable, so intake
refuses a type decision for them; beads already pinned to their revision 1
keep their meaning.

Schema 60 also adds `social`: a greeting, thanks, compliment, sympathy or
check-in that tends a relationship and states nothing else. Tending a
relationship is sometimes what a conversation is about, and without a type for
it a reader leaves such messages untyped. A message that also tells something
takes the type of what it tells, so a thank-you that comes with news is typed
by the news.

The typed requests and PostgreSQL adapter live in
`memoriesql.application.engine_intake` and
`memoriesql.infrastructure.postgres.engine_intake`.

## Not in this slice

Relationship records, governed erasure (tombstones and retractions), the outbox
relay to other consumers, and an agent SQL relation over engine chunks. A text
containing U+0000 cannot be stored in PostgreSQL; the engine's sink refuses such
a record before sending it.

Fictional fixtures: `tests/runtime/test_engine_intake.py` covers exact storage,
replay, first-writer-wins, the single late type, ungoverned and malformed
records, one retryable answer for every scope a caller may not both deliver to
and read (enrolled or not, without waiting on its lock), deliver-only and
read-only callers learning nothing about held records, authority, conflicts
with the stored record, immutability, concurrent chunks of one event, writers
taking turns in one scope, a batch that cannot hold back a scope it may not
write or whose ids it names, a scope that cannot take another scope's keys
first, cursors that other scopes' and tenants' deliveries and rollbacks never
change, records accepted before 0056 paged after it, and an impossible zone
offset rejected alone. `tests/unit/test_engine_intake_migration.py` pins the
grants, row-level security, immutability and 0056's single deliverability
predicate. Historical SQL 0001–0055 and records are unchanged.

## Reading a fictional 2.0.1 export for the correction pilot

Core Memory 2.0.1 emits `core_memory.record.v2`. A source-tree development
tool reads a complete fictional export for one workspace and scope. It produces
exact source chunks and the direct correction edges between them. The existing
database intake above still accepts its original producer format.

```sh
python3.13 scripts/project_engine_correction.py --workspace w1 --scope acme \
  < tests/fixtures/engine_201_correction.jsonl
```

Use an export from the beginning of one scoped fictional history. The tool
checks the projected fields, including matching workspace and scope, parent
event, contiguous byte and character ranges, and SHA-256 of each chunk and of
the reassembled event. Identical replayed lines collapse. A reused key with
different bytes, a partial event or an unknown record kind fails the entire
projection. The diagnostic input ceiling is 16 MiB.

`chunks` contains the event ID, chunk ID and exact text of each remaining
text or JSON chunk. A tool call's arguments and output stay out.
`corrections` contains the original record key, arrow and endpoints for
committed, direct chunk-to-chunk `repl`, `withdraws` and `!contradicts`
edges. Replacement and withdrawal point from the newer chunk to the one
that ended. Contradiction is symmetric. Both endpoints must be in the same
projected scope. An erasure in the input suppresses its event's text and all
edges to its chunks, including when older records are replayed in the same
input after the erasure. Reader and tool outcomes, judge verdicts, groups,
name links and other edges produce no projected evidence. A standalone
verdict cannot end a statement.

Every output says `currentness: unassessed`. Absence of an edge can mean an
endpoint was withheld, erased, outside this projection or absent from the
input. A consumer cannot use this projection to choose a current answer.
The command assumes a trusted fictional export. It cannot authenticate its
producer, prove a snapshot complete, authorize a reader or remember erasures
across separate invocations. A durable bridge needs a governed delivery and
read interface, erasure propagation, and replay/restart verification before
it carries real data or supplies an answer in Desktop.

Core Memory 2.0.1's authorized recall can provide a narrower answer when
`include_ended` returns the exact predecessor bead. Its `current: false`
survives erasure of the successor, while the successor and its edge can be
withheld. This confirms that the matching producer bead has ended. A missing
or truncated match leaves currentness unresolved, and a producer match does
not establish a memoriesQL assertion. The v2 export has no such field.
See “What is current” in Core Memory 2.0.1's `docs/architecture.md` at
`2d415bd28416d28273411b8cbffd988fc6dd09f7`.

The fixture contains unmodified lines 5–8 and 65 of the Apache-2.0 Core
Memory `v2.0.1` release's fictional PostgreSQL golden export,
`crates/core-memory-store-postgres/tests/golden/export.jsonl`, at commit
`2d415bd28416d28273411b8cbffd988fc6dd09f7`. The same command accepts that
entire golden export with the workspace and scope above.

Add `--handoff` to include a `handoff` object alongside the projection. It
identifies the producer contract, workspace and scope. `events` retains the
eligible event IDs, record keys, source keys (including optional revision),
engine-assigned revision flag when supplied, capture time, ordering time
and its basis. Parsed occurrence fields preserve source precision, start,
end and time zone when supplied. Unparsed source time text, actor metadata
and arbitrary source attributes stay out. `chunks` binds each eligible
chunk ID to its event, ordinal, byte and character ranges and content hash;
its text appears only in the ordinary projection. `corrections` retains
the committed edge identity, endpoints, arrow and creation time. `erasures`
contains only the event ID, erasure record key, erasure time and position.
An erased event contributes no source key, chunk reference or correction.

Event, correction and erasure rows retain their producer's `seq`, in ascending
order within each list. Chunk references follow event sequence, then chunk
ordinal. Positions are local to the named engine workspace. Gaps are expected.
They establish neither a kernel knowledge frame nor a complete change-feed
cursor. These coordinates let a future receiver reconcile the exact fictional
evidence against its own intake and permissions before issuing citations.

## Binding a complete normalized event to accepted evidence

Schema 61 supplies the Core binding for `core_memory.record.v2` coordinates
through `PostgresEngineIntake.bind_event_evidence`. The trusted producer
supplies the selected enrolled source's canonical ID and a complete text or
JSON event's workspace, event ID and normalized UTF-8 SHA-256. It supplies
the chunk IDs, hashes and byte and character spans in source order. In the
canonical capture, the event's external ID is
`core-memory.v2:<engine workspace>:<engine event UUID>` within that source.
The binding request names the canonical source unit and an already accepted
statement whose evidence includes that unit.

The canonical unit must contain the complete normalized event under the
existing source-text policy. Binding checks the authoritative stored event
identity, the accepted evidence link and the exact normalized UTF-8 bytes.
Both sets of spans are zero-based and half-open. They must partition the
event from offset zero in the same order, and each chunk hash must match its
byte slice. Character offsets count Unicode code points, including combining
marks. The bounds are 256 chunks and 16 MiB of normalized event text.
Binding requires the existing engine delivery and scoped write permission,
plus current canonical query and source-read permission. The binding and
internal resolver require Read Committed transaction isolation.

A span must start and end on a UTF-8 code-point boundary, every chunk must
hold at least one byte, and an event with no text cannot be bound.

An equivalent replay returns `already_bound`. A different unit of the same
canonical event, a different digest or a different ordered chunk map under the
same enrolled source, engine workspace and engine event ID conflicts,
preserving the first binding. A unit that belongs to another event is
unavailable, not a conflict, whether or not the event is bound. A chunk ID can
belong to only one event in the same enrolled source and engine workspace.
Binding creates no source text copy and does not accept a statement or apply
an engine judgment.

### What a binding request answers

Binding is atomic. A refusal adds no event or chunk mappings and leaves any
existing binding intact.

| Answer | When | What to do |
|---|---|---|
| `bound` | The event and every chunk were verified and stored. | Nothing. |
| `already_bound` | The same event was already bound with the same unit, digest and ordered chunks. | Nothing. Resending is always safe. |
| `PermissionError`: `engine evidence is unavailable` | The credential lacks a required permission; or the source is not an enrolled engine scope, or is revoked; or the statement is not accepted, does not cite the unit, or the unit is not this engine workspace's event, whether or not that event is already bound. These are one answer, so it never shows which, or whether anything exists. | Check the unit, statement and engine workspace, and the credential's grants. |
| `EngineIntakeBusy` | Lock timeout or deadlock retries ran out, or PostgreSQL canceled a statement, including on statement timeout. The transaction rolled back. | Resend the same request. |
| `23505` `engine event evidence conflict` | The event is already bound, and the request names a different unit of the same canonical event, a different digest or a different chunk list; or one of its chunk IDs belongs to another event or appears twice in the request. The first binding is kept. | Stop. A binding is never replaced. |
| `22023` `engine event evidence does not match normalized source` | The unit serves no normalized text, the text is over 16 MiB, or its SHA-256 is not `event_sha256`. | Recompute the event digest from the normalized text. |
| `22023` `invalid engine chunk span` | A chunk is malformed, empty, out of order, overlaps, leaves a gap, does not start where the last one ended, or runs past the text. | Send every chunk in source order from offset zero. |
| `22023` `engine chunk span does not match normalized source` | A chunk's SHA-256 or character count does not match its bytes. | Recompute that chunk's digest and character offsets. |
| `22023` `invalid UTF-8 engine chunk span` | A byte span ends inside a code point. | Move the boundary. |
| `22023` `incomplete engine event evidence` | The chunks stop before the end of the text. | Send the whole event. |
| `22023` `invalid engine event evidence` | The SQL request fails validation after the enrolled-source authority check. | Fix the request. |
| `25001` `engine evidence requires read committed` | The transaction is not Read Committed. Nothing was stored. | Use Read Committed. |

Under Read Committed, SQL checks enrolled-source authority before validating
the request body or looking up a stored binding. A SQL request without an
authorized enrolled engine source returns `engine evidence is unavailable`.
The Python adapter validates its request model before calling SQL.

The internal resolver
`resolve_engine_chunk_evidence_v1(source_object_id, engine_workspace, engine_event_id, chunk_id)`
returns the canonical event ID, unit ID and content pin with the verified
chunk offsets and hash. Absent and unauthorized bindings both return
`engine evidence is unavailable`. A citation must still use the source
reference delivered by the agent's own query result, with its matching unit
ID and canonical content pin. Use the chunk's character interval in the
existing [same-run `read_source_text` request](verification/pr-05-agent-source-text-view.md).
Split long chunks into consecutive intervals of up to 4096 characters to
stay within the 16384 UTF-8 byte limit for each entry. Group the intervals
into requests of up to eight entries within each reply's `max_bytes`
budget. Join the returned slices in order before checking the chunk's byte
length and SHA-256. A different run or a revoked source returns `unavailable`
with no text. Standalone reads check the delivering result's expiry.
Checkpoint reads check the checkpoint's retention and exact roots and can
keep a result available past its standalone expiry.
The canonical pin can be a sealed inventory hash and is distinct from the
chunk hash. The reader's current permission and result-closure checks apply
each time the citation opens.

For example, the fictional `w1` / `acme` export above identifies event
`30fa9d28-8c4b-86c3-9c25-519bcd2f3df1` and chunk
`9f360cd9-879d-834e-9617-78336d52f80c`. That chunk covers `[0, 64)` on
both axes and hashes to
`122993b122c03dfae38f8dab6e285b59b83f3538f3e57512ba7e8a632f25fc28`.
The installed runtime case uses a fictional event with two multibyte chunks
to exercise the same read path and verify that a source revocation closes
the citation. Correction application is described in
[Applying a correction to a claim](#applying-a-correction-to-a-claim).
Per-event engine erasure is not in any slice yet. Schema 61 stores immutable
bindings.

### Finding accepted statements that cite a source

In a canonical investigation run, take the `source_unit_id` and
`content_sha256` delivered by `memory_v1.statement_sources`. Bind them as
`$1` of type `source_unit_ref` and `$2` of type `text` in this `query` step.
Use the run's historical frame to include accepted predecessors. The caller
still needs current permission to read each dependency.

```sql
SELECT s.bead_id, s.bead_version_id, s.statement_id, s.text,
       ss.evidence_ref, ss.source_unit_id, ss.content_sha256
FROM memory_v1.statement_sources ss
JOIN memory_v1.statements s ON s.statement_id = ss.statement_id
WHERE ss.source_unit_id = $1 AND ss.content_sha256 = $2
ORDER BY s.statement_id
```

Each row identifies one accepted statement supported by the pinned unit.
Request a bounded page and follow the result's `next_cursor` with
`reuse_result` while `has_more` is true. Several statements may cite the
same unit. Inspect their wording and open the normalized source using the
returned `evidence_ref`, unit and digest in the same run's `read_source_text`.
The unit supports no inference about the particular substring a statement uses.
A completed zero-row result establishes only that the authorized query found
no statement with that unit and digest in the selected frame. If the source
is revoked, its saved page and exact source read become unavailable.

### Following a bound Rust search result

In schema 69 a trusted Desktop Ask host can follow a retained Rust row into a
paired canonical investigation. The host reopens the exact authorized Rust
evidence, supplies its enrolled workspace and scope, and passes the native
event ID, full UTF-8 hash and all ordered chunk IDs and hashes. The broker
checks its private host credential as well as the agent pairing. It uses the
owner's claim-read opt-in for this exact canonical source and pairing.

The canonical reader compares the complete event to its immutable intake
binding and obtains the stored source unit and its **canonical** inventory
digest. The normalized Rust text hash can differ from this digest. The broker
runs the statement query in the agent's own investigation at its historical
frame and returns statement text with the actual delivered result, access
context and source evidence. The operation withholds the response if the
complete set exceeds 16 statements or 65,536 bytes.

A partial event, equal text from an unbound event, or a revoked enrollment
cannot identify an available citation. The bridge requires a pre-existing
binding from trusted intake. The ordinary agent read interface has no
native-tuple resolver. See the [trusted host guide](trusted-query-host.md)
for configuration and the [CLI reference](cli.md) for the separate
evidence-bound claim read.

## Applying a correction to a claim

A committed correction edge between two chunks can become one governed event
on an accepted claim. This runs after each chunk is bound to an accepted
statement above. The engine decides nothing here. It supplies no acceptance
authority and the edge never creates, accepts or changes a bead, statement or
claim body.

| Edge | Claim event on the target claim | Related claim |
| --- | --- | --- |
| `repl` | `supersede` | the origin chunk's claim |
| `withdraws` | `retract` | none |
| `!contradicts` | `dispute` | the origin chunk's claim |

The target is the chunk that ended and the origin is the chunk that ended it.
A withdrawal needs no claim at its origin. A person selects the edge and
supplies the reason and the head of the target claim's events that they
compared. The command goes through the existing human lifecycle command
(`record_claim_event`) under the caller's own authority. A caller without
lifecycle write authority on the target claim is refused. Nothing selects or
applies an edge on its own.

Each endpoint must pin the claim's accepted statement with its unit and content
digest. Two chunks that resolve to the same statement must pin the same unit and
digest, and the pin is recorded once. If the pins differ, the edge is refused
with `correction evidence pins disagree about the shared statement`. The other
refusals happen before any write: an arrow other than the three above, a record
key other than `edge:<arrow>:<origin chunk>:<target chunk>`, endpoints from
different enrollments or producer workspaces, an empty producer workspace, the
same chunk at both ends, a missing target claim, a missing origin claim for
`repl` or `!contradicts`, evidence that is not a statement of its claim, and a
claim correcting itself.

The replay identity is the enrollment, the producer workspace and the edge's
record key. Applying the same edge again with the same payload (target and
related claim, action, reason, evidence and compared head) returns the receipt
of the first application and adds no event. A changed reason, evidence or
compared head under the same identity is refused with the lifecycle's
`idempotency_conflict` and records nothing. If the compared head no longer
matches the claim's last event, the command is refused with the lifecycle's
existing conflict (a serialization failure) and records nothing, so read the
claim again before a new attempt.

Two rechecks keep a claim's state from revealing withdrawal evidence the reader
can no longer open. Both use the existing refusals and do not say whether the
evidence is absent or withheld.

- Schema 62: inspecting a claim whose state depends on a retraction checks
  current authority for the statements behind it. That covers its own retraction,
  the retraction of a claim that supersedes it or disputes it, and the
  retraction of a claim it disputes. Without authority the inspection returns
  the `unavailable` outcome (`bead_relations_unavailable`, SQLSTATE `42501`)
  and no partial state. A reader at an earlier `known` time is checked only for
  retractions recorded by then. An event and its evidence count as committed
  together.
- Schema 63: before a worker receives cached relation candidates for a
  revision-6 task, the same withdrawal evidence and the task's origin are
  checked again. If either was revoked since the task was created, delivery
  fails with `relation_candidate_unavailable` (SQLSTATE `42501`) and the worker
  receives no candidate content.

The installed runtime cases in `tests/runtime/test_authored_relations.py` use
fictional data. They cover a committed replacement, history and replay, a
worker credential refused as a writer, a dispute and a withdrawal, a stale
compared head, a superseded claim whose superseder was withdrawn on revoked
evidence (`test_superseded_claim_withholds_state_when_its_superseder_withdrawal_is_withheld`),
and both rechecks.

Schema 68 adds an owner opt-in per source enrollment and agent pairing. From a
canonical query row carrying the statement and its exact source evidence, the
paired agent can follow accepted claims and their recorded revisions. A Rust
bead or chunk ID alone cannot identify a delivered canonical row. See the
[CLI reference](cli.md) for enrollment, reading and revocation.

## Complete text events in the private capture build

The schema-69 candidate exposes `PostgresEngineCapture` from
`memoriesql.infrastructure.postgres.engine_capture`. This development path
requires the matching Core wheel and a trusted engine producer. The installed
version label alone cannot establish that the interface is present.

1. Bind an idle dedicated connection to the current operator credential
   digest, a `KernelCaptureBinding` for the enrolled engine scope, the
   approved producer policy, engine workspace and exact scope. Keep these
   out of user and model request data. The upstream producer must verify the
   actual live event with the restricted engine reader.
2. Call `submit` with the immutable event ID, complete normalized UTF-8
   text, digest, ordered native chunk spans and occurrence time. Spans must
   partition characters and bytes exactly. Evidence transport pages have
   separate boundaries. Keep the event, bead, source-unit and task IDs
   together. Lost acknowledgement recovery presents the identical event.
3. A separate authorized scheduler calls `activate_pending` with those IDs,
   a dispatch policy and the approved vocabulary. Only the existing worker
   may apply validated output. Source delivery grants no provider access.
   `inspect_pending` verifies the package and the four IDs before reporting
   state. Never treat a policy pause as a terminal failure.
4. After acceptance, recover the same verified event and call
   `bind_accepted` with all three expected Core IDs. A supported statement
   must actually cite the source unit. A caller cannot supply a statement
   ID or infer a binding from matching text. Recheck live engine access
   separately on disclosure. The canonical broker also requires current
   enrollment, principal, run and evidence authority.

The socket-host suite includes `query_host_engine_capture`,
`query_host_engine_capture_correction`, `query_host_engine_capture_assessment`,
`query_host_owner_claim_review` and `query_host_paired_claim_read`. The owner
review case runs the [installed CLI](cli.md#review-an-accepted-claim) in fresh
processes under a non-inheriting login. These cases exercise the normal
transaction and worker paths with fictional inputs and controlled model
outputs. They do not establish model accuracy or authorize rollout.

## Private schema 70 and live evidence

Stop serving during the upgrade. A canonical grant alone can no longer
release a captured engine event whose deletion status is unknown. The
migration does not configure a second database, grant an enrollment,
or authorize new disclosure. The matching Desktop operator guide is
`docs/delivery/native-claim-guard.md`. Its two explicit steps create a
live projection for one authorized local enrollment. With no projection,
the protected paths withhold these events by design.

The capture identity starts with `core-memory.v2:` before the first
citation exists. For each current read, the migration owner must be able
to see exactly one matching live event under the enrolled source, scope
and workspace. Check complete normalized UTF-8 text against the native
digest, and require agreement with the immutable binding when present.
No stored positive status or last successful lookup is sufficient.

This condition follows the evidence of a claim or decision at the
requested cutoff, including related statements. It also applies to
copied range and package reads. A reply representing a complete history
cannot silently drop an inaccessible transition or restore an earlier
claim as current. Request separately supported records independently.
Owners can inspect assessed edges with `relations` and use
[`relationship-review`](cli.md#review-an-assessed-relationship) for their
evidence, support status and decisions. The original mixed inspection
contract continues to withhold an assessment it cannot represent.

Worker reads check the packages selected for use. Existing usage
obligations survive authorization loss. Advancing a capture receipt,
appending a correction and granting access to the raw engine are all
separate actions. An agent following an Ask result still needs current
Rust access. A previously delivered canonical anchor has separate
pairing and source checks plus the live evidence requirement.

The local proof runs inside the read transaction. Access can change
after the transaction ends. The guard neither recalls bytes already
disclosed nor physically removes canonical copies. Legacy import-only
records without this binding, original connector files, backup custody,
and deletion-safe restore need separate treatment.


## Private schema 71 and owner claim history

Upgrade the private registered stream before using this build's owner
`claims inspect` or `claims record` commands. Both require the local human
credential, raw source access, maintenance authority and the protected read
snapshot. The migration grants only execution of two owner commands to
the existing application role. It adds no table access or pairing permission.

The claim read checks the actual evidence, supersession neighbors, derivation
dependencies, related claim changes and withdrawal evidence at the chosen
cutoff. Current permissions and the live-source checks from schema 70 still
apply to historical reads. A cutoff before a derivation was recognized still
requires access to the source identified later. If a copied briefing loses
its source, its claim is withheld. The original plan's claim stays available when
only the briefing is inaccessible. The same rule applies to unrelated
assessment candidates. An unresolved derivation gap never becomes a claim
of independent support.

The owner command rechecks both claim families after the ordinary claim
writer takes its authority lock. This also applies to replay. If a required
source disappeared after inspection, the transaction rolls back without
leaving a new event or receipt. This checks current database evidence
inside the write. A later external deletion can still occur.

`relationship-review inspect` remains the authority for the graph. The legacy
mixed inspection still refuses an assessed edge. Paired Ask retains its own
delivered citation, enrollment opt-in and evidence checks.
