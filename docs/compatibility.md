# Compatibility policy

The read-only `GET /runs/{run_id}/events` endpoint requires a `project_id`
query parameter to enforce project-scoped authorization. The OpenAPI contract
now documents this existing runtime requirement. Clients must provide the
authorized project ID; an omitted scope is rejected rather than inferred.

`GET /deletions/{deletion_id}` requires a `project_id` query parameter for
project-scoped admin authorization. This documents the existing runtime rule;
unscoped status reads are rejected rather than inferred.

The comparison summary and divergence-list GET endpoints require a `project_id`
query parameter for project-scoped authorization. The contract now documents
this existing runtime requirement. Missing scope is rejected, not inferred.

Run list responses may include a nullable `recording_id` identifying the latest
sealed recording associated with a run. Older clients can ignore this optional
field; clients must not interpret its presence as proof of replay eligibility.
Replay eligibility requires separately verified manifest evidence.
Recording summary responses can now include `replay_eligibility` sourced from
their immutable manifest; missing legacy evidence is reported as `ineligible`.
Run summaries alone continue to establish no replay eligibility.
`GET /recordings/{recording_id}` requires the `project_id` query parameter,
matching the existing project-scoped runtime authorization. Unscoped reads
remain rejected rather than inferring a project from the recording ID.

Pagination and run-watch documentation now matches existing runtime
behavior; no server behavior changed. `limit` on runs, run events and
comparison divergences is capped at 500 (projects stay at 1000), as the server
already enforces. Run-event cursor failures use `invalid_cursor`; run and
divergence cursor failures use `invalid_request`. `GET /runs/{run_id}/watch`
requires `project_id`, sends each event's `payload` (not the full `Event`) as
SSE `data`, returns `400 invalid_request` for a `Last-Event-ID` that is not a
UUIDv7, and returns `409 resume_unavailable` for a UUIDv7 that is not a stored
event of the run. The two codes are added to the `Problem.code` enum. Clients
generated from the older contract that sent `limit` above 500 or expected the
full event in `data` were already failing against the server and should follow
the corrected contract.

`POST /projects/{project_id}/imports:verified` replaces the unimplemented
`POST /projects/{project_id}/imports` entry in the contract. The route,
its synchronous `201` result and its `replay:write` scope already existed;
the contract now describes them. The operation gains an optional
`Idempotency-Key`: a keyed retry with the same archive returns the
original result, and the same key with a different archive returns `409`.
Requests without a key behave as before. A malformed key returns `400`;
clients that never sent the header are unaffected.

`GET /projects/{project_id}/recordings/{recording_id}/archive` is now
published. It already existed at runtime with `runs:read`.

`GET /jobs/{job_id}` and `POST /jobs/{job_id}:cancel` require `admin` and a
`project_id` query parameter. The contract previously listed `runs:read`
and `replay:write`. The runtime has always required `admin`, so the
contract now records it; no scope was loosened. Cancel returns `id`,
`status` and `outcome`, now published as `JobCancellation`.

`JobCancellation` adds `kind`, `attempts` and `created_at` (RFC 3339), the
same values `GET /jobs/{job_id}` reports, so a cancel response identifies the
job it cancelled. This is additive: existing fields keep their meaning, and
clients that read only `id`, `status` and `outcome` are unaffected. Clients
that validate responses strictly against the older schema, which set
`additionalProperties: false`, must update to the new contract.

The short-form `events:batch`, `artifacts`, `:seal`, `exports` and
`comparisons` operations now list the `project_id` query parameter that
the runtime already required. `ingestEventBatch`, `uploadArtifact` and
`sealRun` mark `Idempotency-Key` as optional and not read, because those
operations deduplicate by event identity, content hash or run state.

`GET /runs` adds an optional `checkpoint_label` query parameter: only runs
with at least one `state.checkpoint` event whose payload `label` equals it are
listed. This is additive. Without it the list is unchanged, and cursors issued
without it stay valid; a cursor issued under a label is bound to that label.
No event schema changed: the Claude Code recorder's `/anvil-flag` reuses
`state.checkpoint` with the label `claude_code.flag`.

A key bound to another project, and a project that does not exist, both
return `401 unauthenticated`. This documents existing behavior; see
[api-contract.md](api-contract.md#project-scoped-access).

The `anvil-schema` package gains `anvil_schema.capture_policy`,
`anvil_schema.sealing` and `anvil_schema.recording`: the server's mandatory
capture policy, seal, content hash, per-event summary and archive writer,
moved so that a recorder without a server (the Claude Code plugin's local
mode) seals runs with the same code. `anvil_server.policy`,
`anvil_server.sealing` and `anvil_server.bundles` re-export the same names.
This is additive: no REST, event schema, manifest or archive format changed,
and every hash is computed as before. Because the package's public API grows,
`anvil-schema` goes from 1.0.0 to 1.1.0, a minor version, and the Claude Code
plugin's `sdk` extra requires `anvil-schema>=1.1.0`. The Google ADK and Claude
Agent SDK adapters' `sdk` extras, which pinned `anvil-schema==1.0.0`, require
`anvil-schema>=1.1.0,<2`, so every adapter installs beside the current SDK and
beside the others; `tests/test_adapter_sdk_requirements.py` fails if any
adapter's requirement excludes the SDK version in the repository.
`anvil_schema.recording` also gains `jsonb_value`, which renders a payload as PostgreSQL `jsonb` reads
it back; `stored_document` applies it, so a recorder without a server hashes
what the server's seal hashes.

Anvil's public contracts are:

- the REST API (`api/openapi.yaml`, base path `/v1`),
- the runner protocol (`proto/anvil/runner/v1/runner.proto`, over UDS),
- the event/recording JSON schemas (`schema_version`, ANVIL-003),
- the YAML suite format (`apiVersion: anvil.dev/v1alpha1`).

This policy governs how those contracts evolve. Python schema tests,
TypeScript code generation, and CI enforce the mechanical parts.

## Version identifiers

- REST: URI major version (`/v1`). The OpenAPI `info.version` is the
  document version of that major line.
- Runner protocol: protobuf package `anvil.runner.v1` plus the
  `protocol_version` string in `RunnerHello`. A supervisor rejects a hello
  whose major version it does not support; mismatch is fatal, not
  negotiated down silently.
- Events: `schema_version` per event (`"1"`). Projection: pinned
  `projection_version` query parameter.
- Recording manifests: `schema_version` in the manifest. Version 2
  (`schemas/v2/manifest.schema.json`) changed the meaning of
  `payload_sha256` to also cover each event's content hash, so it is a new
  version rather than an edit to version 1. New seals write version 2.
  Version 1 recordings keep their metadata-only digest and still export and
  import; import verifies each archive under the version its manifest
  declares and rejects unknown versions.
- Suites: `apiVersion`/`kind` in the document.
- Pagination cursors: signed version `1` envelopes. Cursor contents are
  opaque and may change only in a backward-compatible way within `/v1`.

## Compatible (additive) changes — allowed within a major version

- New endpoints, new operations, new optional request fields.
- New optional protobuf fields with **new, never-before-used** field
  numbers; new messages; new enum values at the end.
- New response fields. Clients must ignore fields they do not know
  (proto3 unknown-field rules; JSON clients must not fail on extras).
- New error `code` values. Clients must treat unknown codes as generic
  failures of the HTTP status.
- New optional job outcome values and fields. Clients must treat
  `interrupted` as non-successful work and continue to handle unknown
  outcome values as an unspecified failure.

Consumers of enum-valued fields must handle unknown values as
`UNSPECIFIED`/unknown and fail closed, since a newer server may emit newer
values.

## Breaking changes — require a new major version (`/v2`, `anvil.runner.v2`)

- Removing or renaming endpoints, fields, messages, enums or enum values.
- **Renumbering or reusing protobuf field numbers.** Numbers are reserved
  forever once used; deleted fields must leave a `reserved` gap.
- Tightening validation of an existing field, changing a field's type or
  meaning, or changing default behavior (budgets, fixture matching,
  redaction).
- Changing error semantics for an existing `code`.
- Changing the scope required by an existing operation, except widening a
  previously over-privileged operation, which must be documented here.

The runner protobuf tag assignments are frozen in the protocol history.
Changes require explicit compatibility review and Python conformance tests,
plus an entry in this file.

## Authorization storage

Migration `0002_authorization` adds project-scoped API keys. Only a SHA-256
hash is persisted; the generated bearer secret is returned once. Keys may be
rotated by creating a replacement with `rotated_from`, and revocation is a
timestamped state transition. The migration rejects unknown scopes and
prevents capture keys from being combined with read or replay access.

## Process for contract changes

1. Update `api/openapi.yaml` and/or `proto/anvil/runner/v1/runner.proto`.
2. Regenerate TypeScript clients using `make generate`. Generated types must compile.
3. Run the Python schema suite and TypeScript contract tests. Check runner
   protobuf breaking changes before publishing an altered protocol.
4. Update `docs/api-contract.md` and this document in the same change.
5. Contract changes ship with fixtures or conformance coverage (ANVIL-006)
   before dependent features land.

## Capture contract corrections and quotas

These changes are additive or correct the server to match the contract
already documented in `docs/api-contract.md`:

- **400 to 413 for oversized capture.** An event over 256 KiB, a batch over
  4 MiB or a run over 64 MiB now fails event ingestion with `413
  payload_too_large` instead of `400 invalid_request`. The contract always
  promised `413`; the `400` was a server bug. Clients that branched on `400`
  for size should branch on `413`.
- **`project_id` query parameter.** `POST /runs/{run_id}/events:batch`,
  `/runs/{run_id}/artifacts` and `/runs/{run_id}:seal` already required it
  at runtime; `api/openapi.yaml` now declares it. The same correction covers
  `listRuns`, `getRun`, `getRecordingProjection`, `createReexecution`,
  `getReexecution` and `metrics`: each already returned `400 invalid_request`
  without `project_id`, and the contract now marks it `in: query`,
  `required: true`. No server behavior changed. A client generated from the
  older contract could not call these operations; regenerated clients must
  pass `project_id`.
- **`Run.stream_id`.** `createRun` already returned the stream registered for
  the run; the schema now declares it. The Python SDK records on that stream
  and sends `project_id` on every batch, which it previously omitted.
- **`client.run(run_id=...)` requires `stream_id` (breaking, Python SDK).**
  Since #410, `client.run(..., run_id=...)` without `stream_id`, or
  `stream_id` without `run_id`, raises `ValueError` before any request. Older
  SDKs accepted `run_id` alone and recorded on a stream of their own, which
  the server refuses because it accepts events only on streams it
  registered. A caller attaching to a run created through the API passes
  both `id` and `stream_id` from the `createRun` response.
- **Capture quotas (`429 throttled`, `Retry-After`).** Event batches and
  artifact uploads are bounded per project by bytes held by open runs and by
  concurrent capture requests. Both are optional operator configuration with
  defaults: `ANVIL_CAPTURE_MAX_OPEN_BYTES` (1 GiB) and
  `ANVIL_CAPTURE_MAX_IN_FLIGHT` (8). Sealing or deleting a run frees its
  bytes. A throttled request writes nothing and is safe to retry.
- **Migration `0011_capture_quota`** adds `runs.capture_bytes` (defaulted to
  0 and backfilled for open runs) and a partial index. It is additive; old
  rows stay valid.
- **Keyed `createApiKey` retries no longer return the secret (security).**
  The idempotency record used to store the full creation response, so the
  plaintext bearer secret sat in `idempotency_keys.response`. That broke the
  rule that only a key hash is persisted. The secret is now returned only by
  the first successful request. A retry with the same key and body still
  returns `201` with the same `id`, `name`, `scopes` and `created_at`, but
  without `secret`. A changed body is still `409 conflict`. A client that
  lost the first response cannot recover the secret; it revokes the key and
  creates a new one. This is a deliberate breaking change to replay
  behavior, made because a stored credential is a defect, not a contract.
- **Artifact names must be exportable (`400`, `409`).** An upload whose name
  contains `/` or `\`, or is `.` or `..`, is now `400 invalid_request`, and
  a second artifact with a name the run already uses is `409 conflict`.
  These uploads used to succeed, but the sealed recording could then never
  be exported (`413` on download) or silently lost an artifact from its
  archive. This is a deliberate tightening: it turns a later, unrecoverable
  failure into an immediate one.
- **Migration `0012_scrub_key_secrets`** removes the `secret` field from
  every stored idempotency response. Earlier keyed creations then replay
  without a secret, as above. The keys themselves stay valid.
- **Migration `0015_artifact_run_scope`** makes an artifact's content hash
  unique per run instead of per project. The same bytes can now be uploaded
  to any number of runs, each getting its own artifact `id`; a repeated
  identical upload to one run still returns the existing artifact. This
  only relaxes a rule: every request that succeeded before succeeds the
  same way.

## Schema migrations

The PostgreSQL job lease store is introduced by the additive
`migrations/0002_jobs.sql` migration. It records attempts and interrupted
worker outcomes without rewriting existing event or recording data.

Migration `0003_run_metadata.sql` adds nullable columns for capture agent,
adapter, adapter version and trace identifiers. Old runs remain readable;
new capture requests persist these fields. `0004_seal_jobs` enables durable
asynchronous sealing. `0005_agent_versions` registers digest-pinned OCI agent
images. Agent versions are project-scoped and enforce the immutable SHA-256
image reference format in PostgreSQL. The registration endpoint does not
execute images or grant execution permissions. The re-execution runner must
enforce isolation and fixture requirements independently before launching a
workload.

`scripts/apply_migrations.py` applies the migrations that `schema_migrations`
does not record, in this order. It refuses to run if `migrations/` and its own
list differ, or if the list below or the loop in `deploy/compose/README.md`
differs from its own.

Apply migrations in order: `0001_core`, `0002_authorization`, `0002_jobs`,
`0002_administration`, `0003_run_metadata`, `0004_seal_jobs`,
`0005_agent_versions`, `0006_archive_jobs`, `0007_comparisons`,
`0008_privacy_deletion`, `0008_attempt_evidence`, `0009_fault_reports`,
`0010_background_jobs`, `0011_capture_quota`, `0012_scrub_key_secrets`,
`0013_reexecutions`, `0014_suites`, `0015_artifact_run_scope`, `0016_project_rls`,
`0017_open_capture_index`, `0018_retention_index`, `0019_spool_delivery`, then
`0020_hot_capture_bytes`.

## Project row-level security

Migration `0016_project_rls` enables and forces row-level security on
`projects`, as on every other project-owned table. The runtime role sees and
updates only the project its transaction is scoped to with `anvil.project_id`;
an unscoped query sees no projects. A plain `INSERT` of a project is still
unscoped, but `INSERT … ON CONFLICT` must be scoped to the new project. This
is a deliberate tightening: SQL that read or changed projects without a scope
now finds no rows. Every API and worker path already scopes its transaction.

## Open capture index

Migration `0017_open_capture_index` replaces the partial index
`runs_open_capture_bytes` (open runs only) with `runs_unsealed_capture_bytes`
(open and sealing runs), which serves the per-project open-bytes quota check.
It builds the index inside the migration's transaction, which blocks writes to
`runs` while it builds. It then drops the old index, which asks for
`ACCESS EXCLUSIVE` on `runs` while the build's `SHARE` lock is held. A quota
charge that read `runs` during the build waits on that `SHARE` lock, so
PostgreSQL can roll the migration back as a deadlock; apply it with ingest
stopped. The migration is published and is not changed.

Migration `0020_hot_capture_bytes` rebuilds `runs_unsealed_capture_bytes`
without `INCLUDE (capture_bytes)`; its name, key and predicate are unchanged.
While the index covered `capture_bytes`, no quota charge could be a HOT update,
so every charge added an entry to every `runs` index and the quota index
bloated until the planner preferred a full scan of `runs_id_project_id_key`
(#529). Charges are now HOT updates. The open-bytes check reads the open runs'
rows instead of an index-only scan. No API, wire format or query changes.

The migration runs in one transaction. Its first statement is
`LOCK TABLE runs IN ACCESS EXCLUSIVE MODE`. It then builds the replacement as
`runs_unsealed_capture_bytes_new`, drops the old index and renames the new one
to `runs_unsealed_capture_bytes`, and holds the lock until commit.

- Every read and write of `runs` waits until the migration commits: API reads
  of runs, run creation, quota charges for batches and uploads, sealing, and
  foreign-key checks from inserts into tables that reference `runs` (events,
  artifacts and the rest). The wait is about the length of the index build.
  The index is partial, so the build sorts only open and sealing runs, but it
  scans the whole `runs` table to find them: the wait grows with the size of
  `runs` and with the number of open and sealing runs. On PostgreSQL 16 the
  build took about 80 to 90 ms with 1.2 million runs, 48,000 of them open or
  sealing, and about 190 ms with 2 million runs. With four quota chargers and
  a reader running against 1.2 million runs, reads waited at most 100 ms and
  charges at most 300 ms (a charge also queues behind other charges of its
  project).
- Before the lock is granted, the migration waits for transactions that
  already read or write `runs` to finish. The migration sets no
  `lock_timeout`, so this wait has no limit: a long report query or a
  transaction left idle on `runs` holds it up for as long as it runs. While it
  waits, every new read and write of `runs` queues behind it, so all ingest
  (run creation, event batches, uploads, sealing) stops until the migration
  has the lock and commits. To bound the wait, see
  [Applying migrations that take strong locks](#applying-migrations-that-take-strong-locks).
- It cannot deadlock with ingest. After the lock is granted the migration asks
  for no other lock on `runs`, so a quota charge that waits on it holds
  nothing the migration needs. Building first under the weaker `SHARE` lock of
  `CREATE INDEX` and then dropping the old index would have upgraded to
  `ACCESS EXCLUSIVE` mid-transaction: a charge that read `runs` during the
  build then waits on the migration while the migration waits on the charge,
  and PostgreSQL rolls the migration back as a deadlock.
- An API request that waits longer than its `statement_timeout` (10 seconds by
  default) is cancelled and answers `503 not_ready`; the migration itself sets
  no lock or statement timeout.

A failure at any step rolls the transaction back and leaves the old index in
place.

## Applying migrations that take strong locks

A migration that locks a table waits for that lock without limit unless the
operator sets one, and while it waits every new statement that needs a
conflicting lock on the table queues behind it. For `runs` that is all
ingest. Apply such a migration (`0017_open_capture_index` and
`0020_hot_capture_bytes` lock `runs`) in one of two ways:

- With ingest paused: stop the API and the worker, or stop sending capture
  traffic, apply the migration, then start them again.
- With a lock timeout set by the operator. `scripts/apply_migrations.py` runs
  each migration through `psql`, which reads libpq's `PGOPTIONS`, so

  ```sh
  PGOPTIONS='-c lock_timeout=5s' python scripts/apply_migrations.py
  ```

  gives up any lock wait after 5 seconds. The migration then fails with
  `canceling statement due to lock timeout`, its transaction rolls back, the
  script exits 1 and ingest carries on; run it again at a quieter time. The
  timeout bounds only each wait for a lock. Once a migration holds its lock,
  ingest still waits for the rest of the migration (for `0020`, the index
  build). Do not use `statement_timeout` for this: it would also cancel the
  build itself.

A migration must not take a lock on a table and later, in the same
transaction, ask for a lock that conflicts with a mode the first one let other
sessions hold (PostgreSQL 16 documentation, section 13.3.1, Table 13.2). A
reader or writer that came in under the first lock blocks the second, and if
it then waits on the migration, for a write the first lock blocks or for a row
the migration changed, PostgreSQL rolls one of them back as a deadlock. A
migration that needs a strong lock takes it first, with
`LOCK TABLE … IN ACCESS EXCLUSIVE MODE`. `tests/test_migration_contract.py`
checks every migration for this; only the published `0017` is exempt.

## Retention index

Migration `0018_retention_index` adds `runs_retention_finished` and
`runs_retention_unfinished`, partial indexes over sealed, unheld runs by
`finished_at` and (for unfinished runs) `created_at`, which serve the
retention sweep. They build inside the migration's transaction, which blocks
writes to `runs` while they build. The worker now sweeps retention when it starts and then at most
once a minute, rather than before every job and on every idle tick.

## Capture key scopes

A key with `capture:write` may now hold only `metrics:read` besides it.
Creating one that also holds `suites:write`, `suites:read` or `admin` is
`400 invalid_request`, as `runs:read` and `replay:write` already were. This is
a deliberate tightening of a security rule (capture keys cannot read or
replay). An existing key with such a combination authorizes nothing, as an
existing `capture:write` plus `runs:read` key already did; replace it with
separate keys.

## Re-execution routes

`createReexecution` and `getReexecution` are now served. This is additive:
the published contract is unchanged, and the routes need `0013_reexecutions`.
The server accepts only what the runner can honour today and answers
`400 invalid_request` for `model_mode: live`, `fault_plan`,
`provider_profile_id` and a non-empty `initial_state`. A recording that
sealing marked replay-ineligible is `409 conflict`. `candidate_run_id` is
always `null`, because the runner's events are not yet stored as a candidate
run. Attempt evidence call budgets may now be `0`, as the `Budgets` schema
already allowed. See [Recorded re-execution](recorded-reexecution.md).

## Suite routes

`createSuite`, `createSuiteVersion`, `createSuiteRun`, `getSuiteRun` and
`getSuiteRunReport` are now served and need `0014_suites`. The contract now
lists the `project_id` query parameter that the unscoped suite paths require,
as every other unscoped path already does. Each path is also served under
`/v1/projects/{project_id}/`. `getSuiteRunReport` answers `409` until the run
has succeeded. A suite version stores the normalized definition, and its
`hash` covers that definition, not local file sizes. `requestDeletion` now
accepts `target_kind: suite` instead of answering `400`. Attempt evidence has
a new `failure_code`, `fixture_mismatch`, for an agent whose calls left the
recording. It was `runner_error` before. The example runner agent now reports
adapter version `1.0.0`, which the suite grammar requires. See
[Regression suite foundations](suites.md#server-suite-runs).

## OpenTelemetry span mapping

`anvil.otel.map_span` now also accepts an `opentelemetry-sdk` `ReadableSpan`
(integer ids) and `ReadableSpan.to_json()` output (`0x`-prefixed ids,
`parent_id`). This widening is additive. Every dictionary accepted before
maps to the same record, and the output shape is unchanged. One input is
now rejected: an all-zero trace, span or parent id, which W3C Trace Context
defines as invalid, raises `ValueError` instead of mapping. Records stay
`replay_safe: false` and `replay_eligibility: ineligible`.
`opentelemetry-sdk` is a test-only dependency, and the SDK runtime does not
import it.

## Problem documents for unrouted requests

An unknown path used to return FastAPI's default `404 application/json`
body `{"detail": "Not Found"}`, and a wrong method `405 {"detail": "Method
Not Allowed"}`. Both now return `application/problem+json`: `404
not_found`, and `405` with the new code `method_not_allowed` and an `Allow`
header. Statuses are unchanged; the body now matches every other error.

## Project creation over HTTP

`POST /v1/projects` (`createProject`) used to answer `503 not_ready` to
every caller, credentials or not, although the server was ready. It now
answers `401` with `WWW-Authenticate: Bearer` when the request carries no
bearer credential, and `501` with the new error code `not_implemented`
otherwise, because projects are provisioned by an operator. Both statuses
are documented on the operation. A new error code is an additive change;
no response that used to succeed changes.

## Tool policy schema

`schemas/policy/v1/policy.schema.json` is new: version 1 of the tool policy
language (`docs/policy-rules.md`). Nothing that existed before reads it, so the
addition breaks nothing. From now on it follows the same rules as the capture
schemas. Version 1 is closed (`additionalProperties: false`), and adding a
field, an effect or a matcher requires `schema_version: "2"`. The parser
refuses any other version rather than guessing.

## Policy replay route

`POST /v1/projects/{project_id}/policy-replays` (`replayPolicy`) is a new
operation, so adding it is compatible. Its request and response schemas
(`PolicyReplayRequest`, `PolicyReplayPage`, `PolicyReplayItem`,
`PolicyReport`, `PolicyDecision`, `ToolPolicy`) are closed. Reports carry
`evaluator_version: "1"`. A change to evaluation that alters any decision
needs a new evaluator version, because report hashes are pinned to it
(`fixtures/policy-replay/v1`). The server now emits version 2; see
[Policy replay evaluator version 2](#policy-replay-evaluator-version-2). A report states whether it is `complete` and
lists the tool activity it could not evaluate under `unevaluated` (each entry
has `event_id` and `reason`; an ambiguous resolution also carries the
`tool_name` it recorded, which may be null); a client must read an incomplete
report as unknown, not as "no change".

## Server redaction of more credential forms

The server's mandatory capture policy now removes credentials it used to store
in cleartext: quoted values after a credential name (`DB_PASSWORD="…"`,
`API_TOKEN='…'`), names with the credential word glued on (`PGPASSWORD=…`, and
payload keys such as `PGPASSWORD`), `Authorization: Basic …`, and YAML block
scalars under a credential name (`password: |`). This changes default
redaction behavior, which this policy lists as breaking, and is made
deliberately because a stored credential is a defect, not a contract. Values
under 6 characters are still kept. Events captured from now on that hold these
forms are stored with `[REDACTED]` and lose replay eligibility, as other
redacted events already do. Stored events are not rewritten.

Verified import applies the same policy and refuses with `400 invalid_request`
any archive that it would redact (`import_verified_recording`). An archive
exported before this change that holds one of these forms, such as
`PGPASSWORD=…` or `TOKEN="…"` inside a string, can therefore no longer be
imported. No published fixture or canonical hash changes. See
[capture-policy.md](capture-policy.md#what-it-removes).

## Server redaction inside innocent assignments

The server's mandatory capture policy used to read `NAME=value` and
`NAME: value` assignments in passes that skipped over every value they
matched, so an innocent name hid the credentials in its value:
`https://h/p?access_token=…`, `env: DB_PASSWORD=…` and
`see https://h/cb?client_secret=…` were stored in cleartext. Those passes are
unchanged, and a last scan over their output now judges every name, including
names inside another assignment's value and query parameters, and redacts
those credentials. The scan only adds redactions: nothing the policy removed
before is kept now. A credential it finds in a query parameter ends at the
`&` that starts the next parameter, so
`https://h/cb?access_token=…&page=2` becomes
`https://h/cb?access_token=[REDACTED]&page=2`, and one straight after `://`
ends at `@`. This changes default redaction behavior, which this policy
lists as breaking, and is made deliberately because a stored credential is a
defect, not a contract. Events captured from now on that hold these forms are
stored with `[REDACTED]` and lose replay eligibility. Stored events are not
rewritten.

Verified import applies the same policy and refuses with `400 invalid_request`
any archive that it would redact (`import_verified_recording`). An archive
exported before this change that holds a credential inside an innocent value,
such as `https://h/p?access_token=…`, can therefore no longer be imported. No
published fixture or canonical hash changes. See
[capture-policy.md](capture-policy.md#what-it-removes).

## Server redaction of command, repr and escaped-JSON credentials

The server's mandatory capture policy used to store these credentials in
cleartext: the password in curl's user flag (`curl -u admin:…`,
`--user admin:…`), `MYSQL_PWD=…` (and a `MYSQL_PWD` payload key), Python dict
reprs (`{'password': '…'}`), JSON escaped inside a string
(`{\"password\": \"…\"}`) and `Basic` credentials after a quoted
subscript (`headers["Authorization"] = "Basic …"`). It now replaces each
secret with `[REDACTED]` and keeps the text around it, including the curl
user and the `Basic` scheme. The scan only adds redactions: nothing the
policy removed before is kept now. A curl command spans from the word `curl`
to the next line break that does not follow a backslash; quotes, `;`, `|`,
`&`, backticks and prose end nothing, so the rule fails closed. Every user
flag in that span has its password replaced, including a `-u` of another
command later on the same line (`curl … && docker run -u 1000:[REDACTED]`).
That is a documented false positive: the event loses replay eligibility. A
`-u` on a line with no `curl` word, or before the `curl` word on its line
(`docker run -u 1000:1000`), `curl -u user` without a password, dict-repr
values under 6 characters, `PWD=` and `headers["Accept"] = "…"` are kept.
Inside a JSON-encoded string or a repr an encoded `\n` is no line break, so a
`-u` on an encoded line after one holding `curl` is redacted too.
A known gap remains: a `-u` after a quoted argument that spans lines
(`curl -d '{…}' -u …` with line breaks in the body) is on a later line, so
its password is kept.
This changes default redaction behavior, which this policy lists as
breaking, and is made deliberately because a stored credential is a defect,
not a contract. Events captured from now on that hold these forms are stored
with `[REDACTED]` and lose replay eligibility. Stored events are not
rewritten. Local recorder mode applies the same policy, so its recordings
change the same way.

Verified import applies the same policy and refuses with `400 invalid_request`
any archive that it would redact (`import_verified_recording`). An archive
exported before this change that holds one of these forms, such as
`curl -u admin:…` in a tool's arguments, can therefore no longer be imported.
No published fixture or canonical hash changes. See
[capture-policy.md](capture-policy.md#what-it-removes).

## Replay-safe Claude Agent SDK captures

The Claude Agent SDK adapter (`anvil-claude-agent-sdk` 0.1.0) used to set
`replay_safe: false` on every payload. It now sets `replay_safe: true` on the
payloads of a run it can prove a replay substitutes: built-in tools disabled
with `tools=[]`, and only model calls and calls to MCP tools of the options'
own servers (see
[claude-agent-sdk.md](claude-agent-sdk.md#replay-eligibility)). Every other
run keeps `replay_safe: false` everywhere, as before. Such a run can now seal
`replay_eligibility: eligible`, which the MCP fixture generator and
re-execution accept. The flag and `replay_eligibility` are existing fields with
an unchanged meaning, so this changes what the adapter claims, not the
contract, and consumers that already trust only `eligible` recordings need no
change. Recordings sealed before keep their manifests.

`tool.requested` payloads from the adapter now carry `arguments_schema_digest`
for calls to MCP tools of the servers in `options.mcp_servers`, whether or not
built-in tools are off. The field has always been optional in event
`schema_version` `"1"`, so no schema version changes. A comparison between a
capture made before this change and one made after reports a `tool_identity`
difference at `/arguments_schema_digest` for those calls, and differences in
`replay_safe`; the comparison is right that the recordings differ.
`ClaudeCapture(run, model_chunks=False)` is a new option that records no
`model.chunk` events; the default records them as before.

The digest has one definition, `anvil_schema.canonical.tool_schema_digest`
(SHA-256 of the RFC 8785 `inputSchema`), which `anvil_server.replay.mcp`
now calls instead of computing its own. Its value is unchanged, so no fixture
plan, fixture manifest or published fixture hash changes. The RFC 8785
implementation moved from `anvil_server.canonical` to
`anvil_schema.canonical` and is re-exported unchanged, including
`CanonicalizationError`. A generated MCP fixture server configuration has one
more argument, the `anvil_schema` directory its boot binds; configurations
are written per replay and never stored, so none in use goes stale.

## Python SDK keeps Anthropic usage counts

The Python capture SDK no longer redacts `budget_tokens` (a Messages request's
thinking budget), `thinking_tokens` or the cache usage counts
`ephemeral_5m_input_tokens` and `ephemeral_1h_input_tokens`. They are integer
counts, but the credential-key rule read `tokens` after `budget`, `thinking`
or a lifetime such as `5m` as a credential, so every Claude Code capture held
a redaction and could never seal replay-eligible. This changes default
redaction behavior, which this policy lists as breaking, and is made
deliberately: the rule's stated intent is to keep usage counts, and the
change only keeps these shapes, each with exactly these words before `tokens`
(in any spelling the key rule already splits the same way, such as
`budgetTokens`): `budget_tokens`, `thinking_tokens` and
`ephemeral_<digits><s|m|h|d>_input_tokens`. Words after `tokens` that name no
credential are kept, as for every usage key (`thinking_tokens_value`, like
`max_tokens_jwt`). `budget`,
`thinking` and `ephemeral` do not become usage words, so
`max_thinking_tokens` is still scrubbed as before; ephemeral tokens are a
credential, so `ephemeral_tokens`, `ephemeralTokens`, `cached_ephemeral_tokens`
and `ephemeral_5m_output_tokens` are still scrubbed; and a unit after a number
is not skipped anywhere else, so `1p_tokens` and `max_5m_tokens` are still
scrubbed. Keys that name a credential are still scrubbed too
(`budget_access_tokens`, `ephemeral_1h_access_tokens`, `5m_refresh_tokens`).
The server's mandatory policy never redacted these keys. Events captured
before keep their `[REDACTED]` values and `replay_safe: false`.

## Server redaction of doubled quotes and nested quoted assignments

The server's mandatory capture policy used to store these credentials in
cleartext: a single-quoted value holding `''`, the YAML and SQL escape for
one `'` (`password: 'it''s …'`, `{'password': 'it''s …'}`), and a quoted
value nested in a credential's value (`a='api_key: token='…'`, where only
`token=` was replaced). A single-quoted value now ends at the first `'` that
is not part of a `''` pair. A nested assignment after a credential name and
its separator (a nested head such as `token=` or `k:`, then a quoted value)
is now replaced, head and value together: `a='api_key: token='…'` becomes
`a='api_key: [REDACTED]`. Where a value's end cannot be told, the policy fails
closed and replaces the rest of the line: a single-quoted value after a
credential name with no closing quote on its line, or of 4097 or more
characters, each `''` counting as one (such values used to be kept whole; a
closed value of up to 4096 characters is still replaced up to its closing
quote), and a nested quoted value that does not close on its line, is longer
than 4096 characters, or has anything but a blank, `,`, `;` or the end of the
string after its closing quote. This holds whatever the other rules replace
inside the nested value or later on its line. Values under 6 characters
(for a nested assignment, its head and value together), contractions and
prose apostrophes, and any value after a non-credential name are kept as
before.

In the curl rule, an encoded blank or continuation between a user flag and
its argument now counts after any run of backslashes, not one to eight, so
a continuation encoded three times (12 backslashes, as in a `command` inside
tool-call `arguments` inside a `tool_calls` list) no longer hides the
password.

The policy now runs in stages. Stage 0 finds the nested values in the input
and replaces nothing. Stage 1 is every rule as it was before this change,
unchanged and in the same order, except for the curl rule's encoded blanks
above, so its output holds every redaction those rules made. Each nested
value is followed through stage 1's rules by position and then replaced in
stage 1's output, so replacing it cannot hide from those rules anything they
read inside it (a `curl` word whose line continues, a private key's first
line, the quote that closes a credential's own value), and nothing they
rewrite can keep it. Stage 2 runs over that output and only replaces more text
with `[REDACTED]`: the dict-repr and `name: '…'` rules and the scan for names
inside other values, each reading `''` as an escape. So nothing the policy
removed before is kept now. Running the new readings between the old rules,
as an earlier version of this change did, kept secrets the old rules removed,
such as `x=password: api_key: …='x'` and an innocent value ending in `''`
before `'password': '…'`. An earlier version that matched nested values in
stage 1's output against values collected from the input kept a nested value
whenever stage 1 changed text inside it or later on its line.
Tests hold each such input, and a fixed corpus of
6,664 texts (doubled quotes, unclosed and 4096-character values, chained
names, nested heads and separators that cross a line, next to credential
forms) checks that the secret is gone from every text except 12 that the
previous policy kept too. This changes default redaction behavior, which this policy lists as
breaking, and is made deliberately because a stored credential is a defect,
not a contract. Events captured from now on that hold these forms are stored
with `[REDACTED]` and lose replay eligibility. Stored events are not
rewritten. Local recorder mode applies the same policy, so its recordings
change the same way.

Verified import applies the same policy and refuses with `400 invalid_request`
any archive that it would redact (`import_verified_recording`). An archive
exported before this change that holds one of these forms can therefore no
longer be imported. No published fixture or canonical hash changes. See
[capture-policy.md](capture-policy.md#what-it-removes).

## Server redaction of escaped, unclosed and glued quotes, encoded breaks and argv lists

The server's mandatory capture policy used to store these credentials in
cleartext (#496): a double-quoted value holding an escaped quote
(`password: "abc\"defghij"`) or with no closing quote
(`password: "abcdefgh`), a single-quoted value holding an apostrophe
(`password: 'it's a long secret phrase'`), the text glued after a value's
closing quote (`password='abcdef'ghi` kept `ghi`), a credential name glued
to a JSON-encoded line break (`"line\napi_key=…"`), a `curl` word glued to
an ANSI colour code or an encoded blank (`\u000a`, `\f`, `\x0c`), and a
curl command written as a pretty-printed JSON array or a YAML block list.
Each is now replaced:

- A double-quoted value after a credential name honours backslash escapes.
  One of 6 or more characters with no closing quote on its line runs to the
  end of the line, so `PASSWORD="abcdefgh\"ijkl"`, which was stored as
  `PASSWORD="[REDACTED]"ijkl"`, is now `PASSWORD="[REDACTED]`.
- A quoted value after a credential name with text glued after its closing
  quote is replaced to the end of the line. A quote followed by a blank,
  the end of the string, the other quote, `[REDACTED]` or one of
  `` , ; : . ! ? ) ] } > | & < \ ` `` still closes the value as before.
- A single-quoted value read through an apostrophe between a letter or
  digit and a letter is replaced when it holds 12 or more characters. Short
  phrases such as `token: 'it's here'` are kept as before.
- A name glued to an encoded line break, tab or form feed, or an ANSI
  colour code, is judged without the letters the encoding left on it.
- A `curl` word glued to such an encoding or ANSI code is a curl command.
  A JSON array with `"curl"` runs to the end of the line of the `]` that
  closes it, skipping `]` inside its strings (#497), and a YAML list with a `curl` item runs over the items after it, where
  a flag's argument is the next item.

One change keeps text the policy used to replace. A base64 value's `=`
padding right before the quote that closes its field read as a nested
assignment, so everything after it on the line was replaced:
`{"auth": "token=YWJjZGVmZ2g=", "note": "keep this text"}` was stored as
`{"auth": "[REDACTED]`. Now, when such a quote is followed by `,`, a closing
bracket or the end of the string and the line holds an odd number of that
quote before the credential name, the quote closes the field: only the
base64 value is replaced and the next fields are kept. A differential check
against the previous policy over the corpus and test inputs and 640,000
generated inputs found no other text it replaced that is now kept; every
such input had the kept text after a quote of this kind.

These readings run in a new stage 3, over stage 2's output, and only replace
more text, so nothing else the policy removed before is kept now. Of the 12
texts in the #484 corpus whose secret the previous policy kept, all 12 are
now redacted. This changes default redaction behavior, which this policy
lists as breaking, and is made deliberately because a stored credential is a
defect, not a contract. Events captured from now on that hold these forms
are stored with `[REDACTED]` and lose replay eligibility; events with a
base64 value as above may now keep the fields after it, and lose replay
eligibility as before. Stored events are not rewritten. Local recorder mode
applies the same policy, so its recordings change the same way.

Verified import applies the same policy and refuses with `400 invalid_request`
any archive that it would redact (`import_verified_recording`). An archive
exported before this change that holds one of these forms can therefore no
longer be imported. No published fixture or canonical hash changes. See
[capture-policy.md](capture-policy.md#what-it-removes).

## Server redaction of curl in YAML flow lists and escaped quotes in dict reprs

The server's mandatory capture policy used to store these credentials in
cleartext (#498): a curl password in an argv list written as a YAML flow
list (`[curl, -u, admin:…]`, `args: [curl, -u, "admin:…"]`), and a dict
repr's double-quoted value holding an escaped quote
(`{'password': "abc\"defghij"}`). Each is now replaced:

- A bare or single-quoted `curl` item followed by a `,`, perhaps after
  blanks, in a `[` list runs to the `]` that closes the list, found as for a
  JSON argv list (#497) except that a `[REDACTED]` marker an earlier rule
  wrote between items is skipped rather than read as nesting, or to
  the first `]` when nesting or an open string makes the list ambiguous. A
  user flag's argument is the next item, or the rest of the flag's own item
  (`-uadmin:…`, `--user=admin:…`). The password from the item's first `:`
  to the item's end is replaced; the item's quotes and the items after it
  are kept: `[curl, -u, admin:hunter2secret, https://x]` is now stored as
  `[curl, -u, admin:[REDACTED], https://x]`. A list that the first stage
  already read on the `curl` word's line keeps that stage's result.
- A credential's double-quoted value in a dict repr (`'password': "…"`) is
  read strictly, as `password: "…"` has been since #496: backslash escapes
  are honoured, and a value of 6 or more characters with no closing quote,
  or with text glued after it, runs to the end of the line. So
  `{'api_key': "abcdefgh\"ij"}`, which was stored as
  `{'api_key': "[REDACTED]"ij"}`, is now `{'api_key': "[REDACTED]`.
- The #497 reading of a pretty-printed JSON argv list is unchanged: where
  it ends a list, and where its scan resumes, are exactly as before, markers
  included. An earlier draft of this change let that reading skip markers
  too; that moved where the scan resumed, so a second curl list on the same
  line as the end of a longer first list was no longer read, and its
  password was kept. Only the flow-list reading above skips markers.

These readings run in stage 3, after the #496 and #497 parts, which read
exactly what they read before, and so only replace more text. A
differential check against the previous policy over the #491 corpus, that
corpus with these forms added, every string in the capture-policy tests and
more than 600,000 generated inputs, including several curl lists on one
line, markers between items and mixed JSON and flow lists, found no
credential it replaced that is now kept. This
changes default redaction behavior, which this policy lists as breaking, and
is made deliberately because a stored credential is a defect, not a
contract. Events captured from now on that hold these forms are stored with
`[REDACTED]` and lose replay eligibility. Stored events are not rewritten.
Local recorder mode applies the same policy, so its recordings change the
same way.

Verified import applies the same policy and refuses with `400 invalid_request`
any archive that it would redact (`import_verified_recording`). An archive
exported before this change that holds one of these forms can therefore no
longer be imported. No published fixture or canonical hash changes. See
[capture-policy.md](capture-policy.md#what-it-removes).

## Python SDK batch timeout scales with batch size

`ExporterConfig` has a new field, `request_timeout_per_mib` (default 2.0
seconds per MiB). An event batch request now waits
`max(request_timeout, request_timeout_per_mib * body MiB)` for the server
instead of a flat `request_timeout`, so a full 4 MiB batch waits up to eight
seconds rather than one. This changes a default, so it is listed here. It is
additive: run creation keeps `request_timeout`; a batch keeps it whenever
`request_timeout` is the larger bound (with the defaults, any batch up to
512 KiB), so a timeout never shrinks; existing `ExporterConfig(...)` calls
stay valid; and `request_timeout_per_mib=0` restores the flat timeout. A server that cannot answer is still detected:
each attempt is bounded, and `max_attempts` is unchanged. The measurements
behind the default are in `docs/sdk.md` and issue #492. No wire format,
schema or server behavior changes.

## Python SDK spool drain timeout scales with batch size

`Spool.drain` has a new keyword, `timeout_per_mib` (default 2.0 seconds per
MiB, the exporter's default). Each drain batch request now waits
`max(timeout, timeout_per_mib * body MiB)` instead of a flat `timeout`, so with
the default five-second `timeout` a full 4 MiB batch waits up to eight seconds.
This changes a default, so it is listed here. It is additive: `timeout` is
still the floor, so no request waits less than the caller asked (with the
defaults, any batch up to 2.5 MiB keeps five seconds); existing calls stay
valid; and `timeout_per_mib=0` restores the flat timeout. The drain still
stops at the first failure, so a server that cannot answer delays it by at
most one bounded request. No wire format, schema or server behavior changes.

## Python SDK spool drain batches per run and stream

`Spool.drain` now starts a new batch whenever `(run_id, stream_id)` changes,
where it used to split only on `run_id` (#506). The server answers
`400 invalid_request` to a batch whose events carry more than one
`stream_id`, and a drain given `project_id` deletes a rejected batch, so a
spool holding one run's records on two streams lost all of them, including
records the server would have stored. Each batch now holds one stream, the
same rule the exporter already follows. This changes behaviour in two ways: a
drain of such a spool makes more requests (one or more per stream, and one
more each time the spooled order moves to another stream), and records are no
longer rejected because another stream shares their batch; only the records
of a stream the server refuses are counted in `SpoolStatus.rejected`. Records
are still sent in the order they were spooled, `max_batch` and the 4 MiB body
limit still apply, and a spool with one stream per run drains exactly as
before. No wire format, schema or server behavior changes.

## Bounded database statement time

The API now sets PostgreSQL `statement_timeout` (10 seconds) and
`idle_in_transaction_session_timeout` (30 seconds) on its connections,
configurable with `ANVIL_DB_STATEMENT_TIMEOUT_SECONDS` and
`ANVIL_DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS`; the worker uses 300 seconds
for both, configurable with `ANVIL_WORKER_DB_STATEMENT_TIMEOUT_SECONDS` and
`ANVIL_WORKER_DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS` (#502). This changes
API behaviour in one way: a request whose statement runs past the limit, for
example one waiting on a row lock or a stalled database, used to wait with no
bound and now answers `503 not_ready` (detail `Database did not answer in
time`) with nothing committed. The status and code are the ones an
unreachable database already produced, so no new status or error code is
added, and the OpenAPI document is unchanged. A request that finished within
the limit behaves as before. Readiness keeps its 4-second budget and now
answers at it even while the probe's connection is still closing. A
deployment that needs the old unbounded behaviour sets the API settings to
`0`. No wire format, schema or migration changes.

## Declared database-timeout response

`api/openapi.yaml` now declares the `503 not_ready` that the server has sent
since #502 when the database cannot be reached or a statement runs past its
time limit (#504). It is one shared response, `DatabaseUnavailable`, with the
existing `Problem` schema, referenced by every operation that reaches the
database. `liveness` and `createProject` never open a connection and do not
declare it; `readiness` keeps its own `503 not_ready` declaration. This is
additive: a newly declared response, with no new status or error code and no
change to any status the server already sends. Clients generated from the
contract, including the dashboard's types, now see the 503 as a declared
`Problem` instead of an undeclared response.

## Dashboard export retries follow the client retry rules

The dashboard's recording export now retries its job and archive reads as
[the API contract](api-contract.md#retries-and-throttling) asks (#508). A
`Retry-After` is a minimum: it used to be cut to 30 seconds, so a client could
retry before the server allowed it. Backoff without `Retry-After` is
exponential with jitter, between one and two times 1, 2, 4, 8 and 16 seconds,
instead of exactly those values. A network drop is retried like a `429` or
`5xx`, where it used to fail the export at once. The consecutive waits of one
read are bounded at 300 seconds in all; a `Retry-After` that would pass that
bound ends the export with an error saying so, rather than retrying early.
Only the dashboard changes. The API, wire formats, schemas and stored data are
unchanged.

## Run list items omit a missing trace id

`GET /runs` and `GET /projects/{project_id}/runs` (`listRuns`) now omit
`trace_id` from an item whose run has no trace id, instead of sending
`"trace_id": null` (#509). The published `Run` schema has always declared
`trace_id` as an optional, non-nullable string with `additionalProperties:
false`, and `createRun` and `getRun` already omitted it (#326), so strict
clients generated from the contract rejected the list page. List items are now
rendered by the same `run_resource` serializer as the single-run responses.
Every other field is unchanged, including the nullable `recording_id`, which
only list items carry. Clients that tested `trace_id === null` should test for
an absent field, as they already do for `getRun`. The OpenAPI document is
unchanged; no migration.

## Python SDK spools capture.gap markers at close

`close()` now hands the spool every `capture.gap` marker the server has not
acknowledged, as well as the events it already spooled (#507). A marker still
pending at close is spooled where its stream lost the event (ahead of the
first queued event of that stream captured after it), and one the worker has
in flight is spooled with that batch, exactly once. A marker whose request
fails with an ambiguous result is now spooled by the worker instead of being
dropped. Before, the loss evidence stayed only in the dying process, so a
later `Spool.drain` delivered the surviving events as a complete stream. This
changes behaviour in three ways: a spool can now hold `capture.gap` records
(redacted like every record, with no payload from the dropped event), so it
fills a little sooner and a drain sends more events; a drained run now carries
its `capture.gap` and reports the loss, as ADR 0003 expects, including after
an outage whose events the drain delivered (spooling an event never removed
its gap); and `ExportStatus.pending_gaps` keeps counting markers spooled at
close, since the server has not received them. `Spool.drain` also moves a
spooled marker's `after_sequence` with it when it renumbers the marker,
provided it named the event just before the marker, so the marker keeps
pointing at the same event. No wire format, schema or server behavior changes.

## Spool recovery evidence beside capture gaps

After an outage, a run whose spooled events a drain later delivered keeps its
`exporter_failure` gap and still seals `sealed_incomplete` (#514, option B).
What is new is evidence of recovery reported beside the gap. Every part is
additive and optional:

- **Ingest query parameter `delivery`.** `POST /runs/{run_id}/events:batch`
  accepts an optional `delivery`. `Spool.drain` now sends `delivery=spool`;
  the exporter's live batches send nothing. The server stores the report in a
  new `events.delivered_from_spool` column (migration `0019_spool_delivery`,
  a column with a constant default, so existing rows read `false` and the
  table is not rewritten). Any other value, or none, is a live delivery: an
  unknown value is ignored rather than refused, so a newer client is never
  rejected for one. An older server ignores the parameter, as it ignores
  every unknown query parameter, so a new SDK drains into it unchanged.
- **New read endpoint `GET /runs/{run_id}/capture-gaps`** (`runs:read`,
  cursor-paged). For each stored `capture.gap` it reports the gap's fields
  and `recovery_evidence_events`: how many events of the gap's stream, other
  than gap markers, were stored from batches reported as a spool drain.
- **Python SDK.** `HTTPTransport` now also sends that one query, after
  `project_id`; it still refuses any other.

It is evidence, not proof. A drain renumbers events, so the server cannot
tell which events were the lost ones, and the count includes events spooled
for other reasons (for example ones still queued at `close()`), so it can
reach `expected_count` while an event is missing. It is reporting only: the
flag is not part of the event, its content hash, the recording manifest or
any seal input, and any `capture:write` key can set it, so it cannot change
a run's capture status, seal, gaps or replay eligibility. Nothing is
resolved, deleted or hidden. Events from an SDK that does not report
delivery, and events stored before this migration, count zero, so an older
SDK reports zero recovered. A duplicate keeps the delivery it was first
stored with. No event schema, `proto/` contract, published fixture or
canonical hash changes. The dashboard shows each gap of an inspected run as
an outage with recovery evidence, partial evidence or an unrecovered loss,
and every one of them as incomplete.

## Server redaction of prefixed string literals

The server's mandatory capture policy used to store a credential in
cleartext when its value was written as a Python string literal with a
prefix, as Python prints bytes headers and settings objects:
`{'token': b'…'}`, `{b'password': rb'…'}`, `password=b'…'`,
`{'api_key': u'…'}`, `{"password": b"…"}` and
`{b'authorization': b'Basic …'}`. A prefix (`b`, `r`, `u`, `f`, `rb`, `br`,
`fr`, `rf`, in any letter case) right before the quote that opens a
credential's value is now part of the quoting: the value is replaced with
`[REDACTED]` and the prefix and quotes are kept, as is the `Basic` scheme.
The same holds after a name glued to an encoded line break or ANSI colour
code (`\napi_key=b'…'`) and in a dict repr encoded inside a JSON string
(`{\"password\": b\"…\"}`), as it does for those forms without a prefix.
The reading runs after every other rule, the JSON-encoded form last of all,
and only adds redactions, so text without such a
literal is redacted exactly as before, and nothing the policy
removed before is kept now. A byte string with no credential name before it,
such as `data=b'…'`, is kept, and values under 6 characters are still kept.
This changes default redaction behavior, which this policy lists as
breaking, and is made deliberately because a stored credential is a defect,
not a contract. Events captured from now on that hold these forms are stored
with `[REDACTED]` and lose replay eligibility. Stored events are not
rewritten. Local recorder mode applies the same policy, so its recordings
change the same way.

Verified import applies the same policy and refuses with `400 invalid_request`
any archive that it would redact (`import_verified_recording`). An archive
exported before this change that holds one of these forms, such as
`{'token': b'…'}` in a tool result, can therefore no longer be imported. No
published fixture or canonical hash changes. See
[capture-policy.md](capture-policy.md#what-it-removes).

## Server redaction of URL passwords holding `@` or blanks, and nested YAML list blocks

The server's mandatory capture policy used to end a URL userinfo password at
its first `@` and skip one holding a blank, so `postgres://admin:P@ss…!@db/app`
kept `ss…!` and `https://bob:correct horse …@host/` was kept whole. A
password now runs to the last `@` before the host, and may hold blanks, as
described in [capture-policy.md](capture-policy.md#what-it-removes). This
reading runs after every other rule and only adds redactions. It may also
replace innocent text: on a line where a URL with a password and no path is
followed by an `@`, the text up to that `@` goes too
(`postgres://app:[REDACTED]@example.com`). A YAML block scalar under a
nested list item (`- - password: |`) is now redacted as one under a plain
list item is. The failure-drill evidence writer (`server/tests/failure_drills.py`)
masks a URL password to its last `@` too.

This changes default redaction behavior, which this policy lists as
breaking, and is made deliberately because a stored credential is a defect,
not a contract. Events captured from now on that hold these forms are stored
with `[REDACTED]` and lose replay eligibility. Stored events are not
rewritten. Local recorder mode applies the same policy, so its recordings
change the same way. Verified import refuses with `400 invalid_request` any
archive that it would redact, so an archive exported before this change that
holds one of these forms can no longer be imported. No published fixture or
canonical hash changes.

## Server redaction of URL passwords holding `/`

The server's mandatory capture policy used to end a URL userinfo password at
its first `/`, so `postgresql+asyncpg://u:Zx9+/…==@db:5432/anvil`, a DSN
libpq and SQLAlchemy accept, was stored whole. A password may now hold a
`/`, as described in [capture-policy.md](capture-policy.md#what-it-removes):
it is replaced and the host kept. The password may start with one `/`.
The reading starts at the first `:` after `://` with no `/`, blank or `@`
before it, so a URL with no such `:`, or whose `:` is followed by a numeric
port and a path, query or fragment, is kept. A `:` in a query or fragment
before any `/` does start it (`https://x.com?u=mailto:a/b@c.com` becomes
`https://x.com?u=mailto:[REDACTED]@c.com`). This reading runs after every
other rule and only adds redactions. It may replace innocent text in a URL
with an empty or non-numeric port and an `@` later in its path:
`ws://host:port/a@b` becomes `ws://host:[REDACTED]@b`, and templated ports
(`http://host:{port}/api/@me`), scp-style `git+ssh://host:org/repo.git@v1.0`,
`docker://registry:latest/image@sha256:…` and `s3://bucket:prefix/key@v2`
are read the same way.

This changes default redaction behavior, which this policy lists as
breaking, and is made deliberately because a stored credential is a defect,
not a contract. Events captured from now on that hold this form are stored
with `[REDACTED]` and lose replay eligibility. Stored events are not
rewritten. Local recorder mode applies the same policy, so its recordings
change the same way. Verified import refuses with `400 invalid_request` any
archive that it would redact, so an archive exported before this change that
holds this form can no longer be imported. No published fixture or
canonical hash changes.

## Sunset and migration

When a `/v2` line is introduced, `/v1` remains available for at least one
milestone with identical semantics for immutable artifacts (recordings,
manifests). Migrations of stored data are explicit, tested forwards and
documented per release; immutable recordings are never rewritten in place

## Nullable run metadata

`Run.agent_name`, `Run.adapter` and `Run.adapter_version` are now declared
`nullable: true`. They stay in `required`, so the keys are always present. The
server has always returned `null` for them when the run row has none:
migration `0003_run_metadata` added the columns as nullable without a
backfill, verified import stores `null` when the archive's `run.started` event
does not name them, and rows inserted directly (such as
`tests/tenant-isolation.sql`) have none. No server behavior changed; the
contract now records what the run list and run detail already returned.

This was chosen over the alternatives as the least disruptive honest fix. A
placeholder string such as `unknown` would change the meaning of the field,
because it cannot be told apart from an agent really named that, and it would
change responses clients already receive. Rejecting new rows with nulls would
leave existing and imported rows violating the contract, and the server cannot
invent metadata an archive never recorded. A client generated from the older
contract typed these fields as non-null strings and could already receive
`null`; regenerated clients must handle it. The dashboard shows such a run as
"Unknown agent" instead of rejecting the whole run page. `RunCreate` is
unchanged: creating a run still requires all three.

## Policy replay evaluator version 2

The server now emits `evaluator_version: "2"` in policy replay reports and
pages. `"2"` is appended to the `evaluator_version` enums of `PolicyReport`
and `PolicyReplayPage`, which become `["1", "2"]`. Appending an enum value is
compatible. `"1"` stays a valid value of the contract, so a report stored
under version 1 still validates. Clients must already treat an enum value they
do not know as unknown and fail closed, so a client generated from the older
contract reads a version 2 report as unknown rather than misreading it; a
regenerated client knows both values. The version changed because decisions
changed, and report hashes are pinned to the evaluator version. The evaluator
version 1 reports in `fixtures/policy-replay/v1` stay unchanged. The server no
longer produces them.

- Reports fold the recording with playback projection version 2, so
  `projection_version` is `"2"` and `projection_hash` is that projection's
  hash. Arguments are matched as recorded: a recorded `""`, `0`, `false`, `[]`
  or `{}` is no longer replaced by `null` or by the payload's `request` field.
  A rule that matches a recorded `""` now applies, so a call that version 1
  wrongly allowed is denied.
- A recording with no terminal run event now has `complete: false`, with
  nothing listed under `unevaluated`. The CLI lists such a run, and any item
  whose `capture_state` is `sealed_incomplete`, under `incomplete_runs` and
  exits 2 rather than 0 or 4. A gate that passed on a run that lost its tail
  now fails.
- Every recording in `fixtures/policy-replay/v1`, evaluated under the same
  policies, gets the same decisions, summary and `unevaluated` list under both
  versions. Only `evaluator_version`, `projection_version` and
  `projection_hash` differ.

Each policy-replay request also writes one `replay` audit row (reason
`policy_replayed`) naming the runs it evaluated. Response bodies are otherwise
unchanged.

## Keyed `createRun` retries

`docs/api-contract.md` said a keyed `createRun` retry replays the stored
response. The server stores only the run and stream ids and re-reads the run,
so a retry returns `201` with the run's current state. The contract now says
so; no success response changed. A retry after the run was deleted used to
fail with `500 internal` and now returns `409 conflict`, a code `createRun`
already declares.

## Closed ToolPolicy contract

`ToolPolicy` in `api/openapi.yaml` is now closed and mirrors
`schemas/policy/v1/policy.schema.json`. It sets `additionalProperties: false`
and describes rules, matches and argument conditions as the new schemas
`ToolPolicyRule`, `ToolPolicyMatch`, `ToolPolicyArgument`, `ToolPolicyGlob` and
`ToolPolicyEffect`. Each rule used to be an open `{ type: object }`. The
contract now documents what the server already enforced: the server has
refused unknown keys, missing fields and malformed globs, pointers and rule
ids with `400` since the route was added. No request that succeeded before
fails now. A client generated from the older contract accepted policies that
the server refused. A regenerated client refuses them before it sends the
request. `server/tests/test_policy_rules.py` fails if `ToolPolicy` and the
policy schema drift apart.

A `400` for an invalid policy now names the policy at the start of `detail`,
as in `proposed: rules[0].id: ...`. A duplicate key inside a policy is
reported the same way, as in `baseline: duplicate key 'default' in a JSON
object`. The status and `code` (`invalid_request`) are unchanged. `detail` is
text for people, so clients must not parse it.

## Deletion responses in the contract

The contract now describes the deletion responses the server already sends.
`requestDeletion` answers `202` with the new `AcceptedDeletion` response, whose
`DeletionAccepted` body adds the `deletion_id` field to the `JobAccepted`
fields. Clients need that id to call `getDeletion`. `Deletion.audit_event_id`
is now `nullable: true`, because it is `null` until the deletion has run. No
field was renamed or removed. A client generated from the older contract
refused both bodies. The deletion `202`, including a keyed retry, now also
carries the `Location` header that every accepted job declares.
