# Anvil: product initiative and implementation architecture

## Purpose and scope

Anvil is a local-first, Apache-2.0 platform for capturing agent runs, inspecting failures, safely replaying recorded interactions, re-executing agents with controlled fixtures, injecting faults and enforcing regression suites in CI.

The core user journey is: instrument a Google ADK agent, capture and seal a failed run, inspect the timeline, export a redacted recording, replay it, re-execute with mock tools and a changed agent, compare behavior, write assertions and run them automatically in CI.

The implementation is tracked in the [product initiative](https://github.com/lewis-mcgillion/anvil/issues/1), with 14 epics and 84 implementation tasks. There is no hosted SaaS, billing, live-production agent deployment or arbitrary untrusted-code execution in the first release.

## Execution semantics

| Mode | Agent code | Model calls | Original tools | Guarantee |
|---|---|---|---|---|
| Recorded playback | Never | Never | Never | Deterministic projection of immutable stored events under a pinned schema/projection version |
| Recorded re-execution | Yes, sandboxed | No | Never | Recorded model and tool responses supplied through checked fixtures; execution itself need not be deterministic |
| Live-model re-execution | Yes, sandboxed | Only through an opt-in broker | Never | Fresh model inference with mocked tools; responses and execution may vary |

Any unmatched or ambiguous tool invocation fails closed. No execution mode silently falls back to production systems. Recorded model responses require an exact canonical request match, so changing a prompt intentionally may require a new model fixture or the opt-in live model mode. Agent code in a local container is trusted project code, not a hardened untrusted-code sandbox.

## Stack, layout and dependencies

- Python 3.12 API and worker in a modular monolith, using FastAPI, Pydantic v2, SQLAlchemy 2 async and asyncpg. PostgreSQL migration SQL remains authoritative, with Alembic managing subsequent revisions. REST is specified by `api/openapi.yaml`; runner control remains a versioned, fail-closed Unix-domain-socket protocol. Contract semantics (errors, scopes, retries, idempotency, cancellation) live in [docs/api-contract.md](api-contract.md); evolution rules live in [docs/compatibility.md](compatibility.md). Runtime modules live under `server/anvil_server/`.
- PostgreSQL for authoritative metadata, immutable event payloads (JSONB), artifacts, suites, job leases and audit events. No Redis or dedicated object storage for MVP.
- Python capture SDK with Google ADK hooks as the first supported integration. OpenTelemetry trace/span IDs correlate capture to existing tracing. LangGraph follows after release.
- React and TypeScript with generated API bindings, accessible components and virtualized timeline rendering.
- OCI-digest-pinned Python runner container with no network, production secrets, host mounts or Docker socket. A separate model broker is the only component allowed to access explicitly configured model endpoints.
- Docker Compose for localhost installation; secure self-host examples with TLS/OIDC follow. Apache-2.0 source, signed release artifacts and SBOMs.

Suggested directories: `server/anvil_server/{api,auth,capture,events,storage,playback,replay,divergence,suites,jobs,broker}`, `api/`, `proto/`, `migrations/`, `sdk/python/`, `adapters/google-adk/`, `runner/python/`, `web/`, `fixtures/`, `examples/`, `benchmarks/`, `deploy/compose/`, `docs/`.

## Storage and versioning

Core entities: `organizations`, `projects`, `principals`, `project_grants`, `api_keys`, `runs`, `run_streams`, `events`, `artifacts`, `recordings`, `agent_versions`, `reexecution_requests`, `jobs`, `reexecution_results`, `comparisons`, `divergences`, `suites`, `suite_versions`, `suite_runs`, `case_results`, `judge_results`, `audit_events` and `deletion_requests`.

All project-owned rows require a project scope. Application authorization and PostgreSQL row-level security reinforce each other. Identifiers are UUIDv7, with original OpenTelemetry trace/span IDs preserved separately. Events are immutable and carry:

```json
{
  "schema_version": "1",
  "event_id": "<uuidv7>",
  "run_id": "<uuidv7>",
  "stream_id": "<uuidv7>",
  "sequence": 12,
  "type": "tool.completed",
  "occurred_at": "2026-01-01T12:00:00.123Z",
  "trace_id": "<32-hex>",
  "span_id": "<16-hex>",
  "parent_event_ids": [],
  "invocation_id": "<uuidv7>",
  "payload": {"tool_name":"inventory.lookup","arguments":{"sku":"ABC"},"result":{"available":true},"redactions":[],"replay_safe":true}
}
```

Event types: `run.started`, `run.completed`, `run.failed`, `message.created`, `model.requested`, `model.chunk`, `model.completed`, `model.failed`, `tool.requested`, `tool.completed`, `tool.failed`, `state.checkpoint`, `capture.gap`, `fault.applied`.

Events are idempotent by event identity plus content hash; conflicting identities/sequences return HTTP 409 without partial insertion. Sequences are per stream, not a fictitious total global order. Causal parents may arrive later; sealing validates them. Capture completeness (`open`, `sealing`, `sealed_complete`, `sealed_incomplete`) differs from execution outcome (`running`, `succeeded`, `failed`, `cancelled`, `unknown`). Sealing is fail-closed unless incomplete evidence is explicitly acknowledged; an immutable manifest records gaps, outcome, replay eligibility and `payload_sha256`. Manifest schema version 2, written by new seals, computes that digest over each event's metadata and the canonical hash of the event as stored, so editing any payload changes it. Version 1 manifests digest event metadata only; they stay verifiable under their original version (see [compatibility.md](compatibility.md)). A sealed run rejects late events and repeated sealing. A gap is never resolved: an ingest batch may report `delivery=spool`, which the server stores beside each new event as recovery evidence for `GET /runs/{run_id}/capture-gaps` (`recovery_evidence_events`), never as an input to sealing, gaps or replay eligibility (see [compatibility.md](compatibility.md#spool-recovery-evidence-beside-capture-gaps)).

The initial PostgreSQL migration is `migrations/0001_core.sql`. It is transactional and records
its applied version in `schema_migrations`; upgrade tooling must apply numbered migrations in order
and must not edit an applied migration. Event identity and `(stream_id, sequence)` are unique
constraints, so a conflicting retry must be translated to `409 Conflict` and its transaction rolled
back without partial insertion. Events and finalized recordings are immutable; attempted updates or
deletes fail explicitly. A failed migration is rolled back by PostgreSQL and releases its transaction
resources; callers must close their database session or return it to the pool.

Database time limits: every connection the API opens carries a PostgreSQL `statement_timeout` of 10 seconds and an `idle_in_transaction_session_timeout` of 30 seconds, set from `ANVIL_DB_STATEMENT_TIMEOUT_SECONDS` and `ANVIL_DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS` (seconds, fractions allowed; `0` sets no limit and leaves the server's or role's setting in force; any other value that is not a finite, non-negative number, or that is above PostgreSQL's maximum of 2147483.647 seconds, stops the API at startup). A statement that waits on a lock, a stuck query or a stalled disk is cancelled by PostgreSQL at the limit, its transaction rolls back, its connection goes back to the pool ready for the next request, and the request answers `503 not_ready` with the detail `Database did not answer in time`. The client also stops waiting 2 seconds after the statement limit (asyncpg `command_timeout`), for a server that stops answering altogether; that connection is discarded and the request answers `503 not_ready`, `Database unavailable`. The 10-second default keeps a failing request, connection cleanup included, inside the CLI's 30-second and the dashboard proxy's 60-second timeouts. Readiness keeps its own 4-second probe budget and answers `503 not_ready` at that budget even while the abandoned probe's connection is still closing. Work meant to run longer keeps its own limit: the worker process (`python -m anvil_server.worker`), which runs sealing, archive export, deletion, comparison, re-execution and suite-run jobs and the retention sweep, uses 300 seconds for both limits, set from `ANVIL_WORKER_DB_STATEMENT_TIMEOUT_SECONDS` and `ANVIL_WORKER_DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS`. Migrations run through `psql` in their own session (`scripts/apply_migrations.py`) and are not bounded by either setting. The seek benchmark (`benchmarks/seek.py`) and the comparison benchmark work jobs as the worker does and use the worker limits. The secret canary scan (`server/tests/test_secret_canary_scan.py`), an offline audit that reads every table after the PostgreSQL suite, sets no statement or idle limit. Archive import is an API request: each of its statements is bounded by the API limit, not the whole import.

Defaults: max event 256 KiB, ingest batch 4 MiB or 500 events, artifact 8 MiB, run 64 MiB, SDK buffer 2000 events or 16 MiB, 30-day retention, list page 100 (max 500; projects max 1000). Failed capture must report gaps, never silently succeed. Artifacts and recordings carry SHA-256 hashes. No pickle or arbitrary object deserialization is accepted from recordings.

### Portable recording bundles

The version-1 `.anvil` format is a ZIP archive containing `manifest.json` and one
`artifacts/<sha256>` entry per manifest artifact. The manifest records
`schema_version`, a non-empty `recording_id`, and each artifact's name, media
type, byte size, and SHA-256 digest. Export rejects mismatched metadata. Import
treats the archive as untrusted: absolute paths, `..` traversal, duplicate or
unexpected entries, unsupported schema versions, payloads over 8 MiB per
artifact or 64 MiB per bundle, and digest mismatches fail explicitly. Import
does not extract to disk and closes each ZIP entry after bounded reading.
Cancellation is owned by the caller through the `io.Reader`/`io.Writer`;
partial output must be discarded rather than treated as a valid bundle.

## Public API

Base `/v1`, JSON over HTTPS except loopback HTTP. Use OpenAPI as source of truth; strict request decoding, stable opaque cursors, scope-bound API keys, idempotency keys on creations, `application/problem+json` errors, `Retry-After` on throttling and `202` for asynchronous jobs.

Capture:

- `POST /projects`, `GET /projects`, `PATCH /projects/{id}`
- `POST /projects/{id}/keys`, `DELETE /projects/{id}/keys/{key}`
- `POST /projects/{id}/runs`, `POST /runs/{id}/events:batch`, `POST /runs/{id}/artifacts`, `POST /runs/{id}:seal`
- `GET /runs`, `GET /runs/{id}`, `GET /runs/{id}/events`, `GET /runs/{id}/watch` (SSE)

Playback and reproduction:

- `GET /recordings/{id}`, `GET /recordings/{id}/projection`
- `POST /recordings/{id}/exports`, `POST /projects/{id}/imports`
- `POST /projects/{id}/agent-versions`, `POST /reexecutions`, `GET /reexecutions/{id}`
- `POST /jobs/{id}:cancel`, `GET /jobs/{id}`
- `POST /comparisons`, `GET /comparisons/{id}`, `GET /comparisons/{id}/divergences`

Testing and operations:

- `POST /projects/{id}/suites`, `POST /suites/{id}/versions`, `POST /suite-runs`, `GET /suite-runs/{id}`, `GET /suite-runs/{id}/report?format=json|junit|markdown`
- `POST /projects/{id}/deletions`, `GET /deletions/{id}`
- `/health/live`, `/health/ready`, operator-scoped `/metrics`

Re-execution requests reference immutable `recording_id`, `agent_version_id`, `model_mode` (`recorded` or `live`), fixture matching policy, explicit initial state, seed, fault plan and budgets. Default limits: 120-second wall time, 20 model calls, 100 tool calls, 20k input and 10k output tokens, and USD 1.00 estimated model spend. Live mode additionally requires an approved provider profile with server-managed credentials and endpoints.

Internal runner protocol messages: `RunnerHello`, `EmitEvents`, `ModelRequest`, `ModelResponse`, `ToolRequest`, `ToolResponse`, `Heartbeat`, `RunnerFinished`. No arbitrary HTTP, filesystem, command execution or original-tool invocation primitive is exposed. The wire contract is `proto/anvil/runner/v1/runner.proto`.

## Replay, comparison and fault design

Use RFC 8785 JSON canonicalization with explicit schema-safe handling of numbers and strings. Strict fixture matching requires logical invocation path, tool name/schema digest, canonical arguments and consumption state. Parallel identical calls must have distinct causal branch identities or produce an ambiguity error. Recorded model fixtures require canonical messages, tools, system instructions and generation settings to match. Source event timestamps must not be used as deterministic order.

Projection is a pure function of the recording and pinned version. Read-only playback never schedules execution. Re-execution produces a new candidate run with manifest including image digest, adapter, fixtures, model mode, fault plan, budgets and outcomes. Comparison reports independently:

- `deterministic`: `pass`, `fail`, `inconclusive`
- `judge`: `pass`, `fail`, `inconclusive`, `not_run`
- `infrastructure`: `ok`, `error`, `cancelled`, `timed_out`
- `alignment_confidence`: `exact`, `partial`, `ambiguous`

Diff dimensions include changed input, prompt, tool name or args, missing/extra calls, control flow, outputs, errors, budgets and capture gaps. Incomplete evidence and ambiguous alignment cannot pass. Optional LLM judges are off by default and cannot override deterministic or infrastructure failures.

Fault plans are versioned, validated and matched to logical calls. Support typed tool exceptions, timeouts, empty responses, malformed responses, JSON pointer changes, truncated streams, provider failures and prompt injection payload fixtures. Fault injection never invokes original tools. Persist every applied or unreached fault as evidence; distinguish simulated latency from measured wall time.

## YAML regression suites and CLI

The initial schema is `apiVersion: anvil.dev/v1alpha1`, `kind: RegressionSuite`. Each case pins recording file/hash, OCI agent image digest, entrypoint, adapter/version, model fixture mode, tool policy, seed, optional fault plan, budgets and assertions. Strictly reject duplicate YAML keys, unknown fields, executable expressions, network fixture URLs, unsafe aliases, out-of-directory paths and mutable image tags.

Supported assertions: exact/contains/schema/JSON-pointer output, tool called/count/arguments/order, fixture consumption, model request, execution outcome, budget, and fault application. Missing evidence is `inconclusive`, not pass. CI judge gating is optional and explicit.

The `anvil` CLI (`server/anvil_server/cli.py`) registers these commands. None of them executes an agent or a tool; `anvil test run` asks the server to run a suite. Exit codes differ by command, and every command exits 130 when the operator interrupts it.

| Command | Purpose | Exit codes |
|---|---|---|
| `anvil report` | Export a computed suite report | 0 success, 1 usage error |
| `anvil playback projection`, `streams`, `play`, `verify` | Inspect a recording | 0 success, 1 usage error, 2 recording cannot be projected, 3 API error |
| `anvil test run` | Run a suite on the server and gate on it | 0 passed, 1 a case failed, 2 invalid suite or input, 3 infrastructure or API error, 4 cancelled, 5 inconclusive |
| `anvil policy replay` | Replay a proposed tool policy over recorded runs | playback codes, plus 4 the policy newly blocks a call |
| `anvil export claude-eval` | Write a `claude plugin eval` case | 0 success, 1 usage error, 2 recording the case format cannot express |
| `anvil corpus review`, `add`, `verify` | Review runs and keep approved ones in a corpus | playback codes, plus 4 refused |

Planned and not built: `doctor`, `capture inspect`, `recording export` and `import`, `replay`, `compare`, `test validate` and `jobs cancel`. Cancel a job through the API with `POST /v1/jobs/{id}:cancel?project_id={project_id}`.

JSON, JUnit and Markdown reports include artifact references and mode/version evidence. Required CI uses recorded responses or stub providers, never flaky live models as deterministic oracles.

## Security and privacy

- Redact on the SDK before buffering/transmission with allowlisted fields, credential scrubbing and configurable JSON pointers. The server applies a stricter second-pass policy. Redaction may remove replay-critical evidence; surface that limitation.
- Production tools never run during any replay. Runner gets no network, original credentials, host directories, production environment variables, Docker socket or general execution access. Fail closed if enforcement is unavailable.
- Keep model credentials solely in the broker; broker checks provider allowlists, budgets, redirect/SSRF protections and audit events. Live inference requires explicit opt-in.
- Local installation binds to loopback. Self-hosted public access requires TLS, OIDC, scoped keys, CSP/CSRF/CORS and hardened deployment templates.
- Treat traces, Markdown, imported archives, judge input and agent output as untrusted data. No agent-provided instructions can alter permissions or runner controls.
- Audit reads, exports, executions and deletions without storing raw prompts in logs. Backups, data deletion, retention and policy changes are documented and tested.
- Retention defaults to 30 days. Deleting a project resource traverses its
  project-scoped derived-resource graph and records immutable deletion evidence;
  active payload bytes are checked against project quotas. Backups have an
  independent, documented expiry and are pruned explicitly.
- Release gates include dependency review, SBOM, license policy, secret detection, signed artifacts and provenance.

## Testing and quality gates

Layers: unit, property testing, cross-language schema contracts, PostgreSQL integration, real ADK integration, replay isolation, API/UI browser tests, adversarial security corpus, CI fixtures, fault/drain/restart resilience, upgrade/restore, compatibility matrix and release smoke tests.

Initial targets, to be benchmarked and refined through ADR rather than represented as achieved results:

| Area | Target |
|---|---|
| Ingestion | 1000 events/second sustained for 30 minutes, 2 KiB/event |
| Ingest p95 | below 250 ms for 100-event batches |
| SDK hot path p95 | below 1 ms/event excluding network |
| Playback | same canonical projection hash across repeated runs |
| Seek p95 | below 250 ms for 10k-event sealed recordings |
| Comparison | below 5 seconds for 10k-event pairs |
| Runner startup p95 | below 5 seconds for cached OCI image |
| Runner cancellation | termination within 10 seconds |
| Isolation | zero successful production-tool network access attempts |
| Secret canaries | zero present in persisted data, exported files, logs and reports |

Measured 2026-12-14 on a GitHub-hosted `ubuntu-latest` runner (4 vCPU AMD EPYC 9V74, 16 GiB RAM, Docker 29.4.2 with runc and cgroup v2), smaller than the reference environment below: runner startup to `RunnerHello` p95 0.31 s and cancellation to container removal at most 0.32 s, over 50 launches each with the cached runner image. Raw samples and host details are in `benchmarks/results/runner-latency-github-actions.json`; the `Runner isolation` workflow reruns `benchmarks/runner_latency.py` on every push and fails when a target is missed. Across the 16 green runs of that workflow from 2026-12-14 to 2026-12-15, each of 50 launches, startup p95 ranged from 0.11 s to 0.51 s (slowest single launch 0.98 s) and the slowest cancellation per run from 0.04 s to 0.49 s. The spread between runs is larger than the spread within most runs, which points at shared-host noise rather than the runner; it was not profiled. The worst run still leaves a margin of about 10 times under the startup target and 20 times under the cancellation target.

`benchmarks/ingest.py` measures ingest batch latency and sustained throughput against a running API and PostgreSQL, with 2 KiB events in 100-event batches. `benchmarks/seek.py` captures 10,000-event runs with the public SDK, seals each through the API and times HTTP seeks to random cursors through `GET .../runs/{run_id}/projection?cursor=`, the playback endpoint. Cold and warm seeks are timed separately. A cold seek is the first read of a recording no process has read since a restart: before each one the harness runs a restart command, `benchmarks/restart_local.sh`, that stops the API, restarts PostgreSQL with `pg_ctl restart` (emptying its shared buffers) and starts the API again as one uvicorn process, waits for `/health/ready`, and then seeks once into a recording of its own, so the API's sealed-run index cache is empty too and the seek reads and orders the events from PostgreSQL. The operating system's page cache is not dropped: the script drops it only with `ANVIL_BENCH_DROP_CACHES=1`, which these runs did not set because it would slow every other process on the shared host, so the events are read from memory rather than disk and a cold seek after a host reboot can be slower. A warm seek is served from the API's cache: 200 seeks into the last recording after its cold seek. The seek target is judged on the cold p95, the worst case a user meets after a restart or deploy, on another API process, or once a recording has left the cache. `benchmarks/comparison.py` captures a baseline and a candidate run of 10,000 events each, the candidate with a different tool result on every tenth turn, seals both, queues each comparison directly with `create_comparison` (the function behind `POST /comparisons`, so the route's authorization and idempotency lock are not exercised), and times `process_comparison`, the worker's comparison job, from reading both runs to storing the report and its 100 findings; time spent queued before a worker picks the job up is not included. Seek and comparison recordings are the same agent run repeated: per ten-event turn, one `model.requested`, six `model.chunk`, one `model.completed`, one `tool.requested` and one `tool.completed`, so about 60% of the events are `model.chunk`, whose text the capture policy redacts to `[REDACTED]`. Their events average about 570 bytes of JSON (470 to 920), far smaller than the 2 KiB events of the ingest benchmark, so a recording of 2 KiB events makes each seek and comparison handle three to four times the data. Ingest and comparison were run once on 2026-12-17 at commit `4c1be35`, and seek at commits `7310917` and `8fd5f35`, in a 4 vCPU cloud development container (Intel Xeon @ 2.30GHz, 16 GiB RAM, Ubuntu 24.04, Python 3.13.18), against a fresh local PostgreSQL 16.15 with default settings and the API as one uvicorn process, all on the same host as the client. Ingest met both targets: over 500 back-to-back batches, batch p50/p95/p99 were 46.5/52.7/61.9 ms; the 30-minute sustained phase at 1000 events/s over 8 lanes accepted all 1,800,000 events with no throttling and never fell behind schedule, with latency from each batch's due time p50/p95/p99 of 50.7/69.0/80.2 ms (max 227 ms) and the API's resident memory between 133.7 and 135.3 MiB. The server ran with `ANVIL_CAPTURE_MAX_OPEN_BYTES=8589934592`, because nothing is sealed during the run. Seek first missed its target: at `7310917`, over 30 cold seeks, each into a different sealed recording, p50/p95/p99 were 301.1/384.2/395.6 ms and only 2 of the 30 were under 250 ms; over 200 warm seeks p50/p95/p99 were 70.8/130.8/158.1 ms (#477). Profiling a cold seek to position 9,992 of 10,000 in a newly started process through the ASGI app (median of 8 restarts) put it at 354 ms: reading the events took 198 ms, of which converting every value of every payload again, though the driver had already decoded the jsonb columns to JSON values, took about 80 ms, a full garbage collection over everything the new process had built at import about 60 ms, and PostgreSQL's execution of the query about 12 ms; ordering took 26 ms, folding the prefix 12 ms, canonically hashing the projection 86 ms and serializing it 13 ms. A cold seek now converts only the uuid and timestamp columns, the API's lifespan collects and freezes its startup heap once, canonical hashing works out the member order of each object shape once, and a one-stream recording is ordered by its sequence without the causal sort; the order, projection and hash are unchanged. The same seek then took 174 ms: reading the events 88 ms, converting included, ordering 5 ms, folding 14 ms, hashing 41 ms and serializing 12 ms. Rerun at `8fd5f35` against a fresh database, seek met its target: over 30 cold seeks p50/p95/p99 were 159.2/224.9/233.8 ms (fastest 117.8 ms, slowest 236.8 ms), all 30 under 250 ms, and over 200 warm seeks 44.1/83.6/96.9 ms (slowest 134.8 ms). A run at `ff3b9f9`, before the one-stream ordering, had a cold p95 of 252.5 ms with two samples at middle positions of 260 and 282 ms, so the margin is about 25 ms and run-to-run noise in the shared container is of that size. Most of what remains of a cold seek is reading and decoding the 10,000 rows, about 90 ms with the garbage collection it sets off, and hashing the projection, about 40 ms at the end of the recording. An earlier run at `4c1be35` timed 200 seeks into one recording, of which only the first was cold (268 ms), and reported a warm p95 as met. Comparison met its target: over 10 comparisons of the same pair, wall time p50 was 0.55 s and the slowest 0.59 s, each reporting `fail` with exact alignment and 100 findings. Raw samples and host details are in `benchmarks/results/ingest-local-container.json`, `seek-local-container.json` and `comparison-local-container.json`. `benchmarks/sdk_hot_path.py` times one public SDK capture call with the exporter draining to an in-process transport, so no network is included. At commit `c9e911c` p95 was 6.07 ms for a short `model_chunk` and 7.93 ms for a 2 KiB `tool_completed`, almost all of it spent checking each event against the whole `oneOf` event schema. The SDK now checks an event against its own type's branch of the schema, prepared once per process with its references inlined, and compiles its redaction and schema patterns once (#473). It was then run three times, on 2026-12-17 at commit `6caa886`, in a 4 vCPU cloud development container (Intel Xeon @ 2.30GHz, 16 GiB RAM, Ubuntu 24.04, Python 3.13.18). In the median run, over 10,000 calls each, p50/p95/p99 were 0.131/0.179/0.488 ms for `model_chunk` and 0.141/0.225/0.625 ms for `tool_completed`, so the 1 ms p95 target is met there; the other two runs had p95 of 0.291/0.266 ms and 0.190/0.172 ms. Raw samples and host details of the median run are in `benchmarks/results/sdk-hot-path-local-container.json`. Runs in one shared container are not a benchmark of the reference environment.

Reference benchmark environment: Linux x86-64, 8 vCPU, 16 GiB RAM, local SSD, single PostgreSQL, documented fixture distribution. Record hardware and raw measurements. Do not claim simulated fault delays are deterministic wall-time guarantees.

## Milestones and rollout

1. **M0 Foundations:** Governance, ADRs, event/OpenAPI/runner contracts, schema fixtures, ADK hook and sandbox feasibility spikes.
2. **M1 Capture & Inspect:** Persist events with honest completeness, instrument supported ADK version, display runs and causal timelines.
3. **M2 Replay & Regression:** Pure playback; isolated runner; recorded tool/model substitution; strict matching; divergence; versioned YAML suites and offline CI.
4. **M3 Reliability & Release:** Fault injection, isolation/security hardening, ops telemetry, benchmarks, docs and reference regression suite.
5. **M4 Expansion:** Broader ADK compatibility, LangGraph adapter, optional live-model brokering/judges, hardened self-host workflows and distributed capacity only when justified.

Release acceptance: a clean checkout installs locally, captures a synthetic ADK agent failure, seals and inspects it, plays it back, safely re-executes an altered agent, detects an injected fault/behavior regression, exports a YAML test and fails or passes correctly in CI. No real tool or provider credentials are required for required recorded-mode tests.

## Issue hierarchy and definition of done

Root initiative is #1. Fourteen epic issues reference their six tasks each, and every task has explicit deliverable, acceptance checks and test obligations. Maintain published issue IDs `ANVIL-001` through `ANVIL-084` as stable references.

Every task is complete only when its feature, negative paths, cancellation behavior where relevant, contract tests, documentation and security checks pass. A baseline update creates a new immutable recording and comparison, never overwrites existing evidence. Schema evolution requires explicit compatibility and migrations. No unresolved blocker may be concealed by a mock-only demo.

Lifecycle compatibility: retention and deletion records are versioned by their
resource identifiers and remain project-scoped. New derived resource kinds must
declare their parent references before they can participate in deletion
traversal; older clients continue to receive explicit errors for unknown kinds.
