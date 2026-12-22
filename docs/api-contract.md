# Anvil API contract

This document defines the cross-cutting REST contract for the Anvil API.
`api/openapi.yaml` is the machine-readable source of truth; this document
is the human-readable policy behind it. Changes to either follow
[docs/compatibility.md](compatibility.md).

## Transport

- Base path `/v1`, JSON over HTTPS everywhere except loopback HTTP on
  local installs.
- Request decoding is strict: unknown fields, wrong types, malformed
  identifiers and out-of-range values fail with `400` and no side effects.
- Request and response sizes are bounded. Defaults: event 256 KiB, event
  batch 4 MiB or 500 events, artifact 8 MiB, run 64 MiB. Over-limit
  payloads fail with `413` and no partial writes. A batch with more than 500
  events fails schema validation with `400`.
- Capture is bounded per project. Bytes held by unsealed runs (`open` or
  `sealing`) are capped by `ANVIL_CAPTURE_MAX_OPEN_BYTES` (default 1 GiB) and
  concurrent event-batch and artifact requests by
  `ANVIL_CAPTURE_MAX_IN_FLIGHT` (default 8). A breach fails with
  `429 throttled`, a `Retry-After` header and no partial writes. A run's bytes
  stay charged until its recording exists or the run is deleted. Queueing a
  seal does not free them. One project's quota never throttles another
  project.

## Errors

All errors use RFC 9457 `application/problem+json`:

```json
{
  "type": "https://anvil.dev/problems/forbidden",
  "title": "Forbidden",
  "status": 403,
  "detail": "Scope replay:write is required for this operation.",
  "code": "forbidden",
  "request_id": "018f3c4a-9c6b-7c2e-9f5a-2d1f0b9a8c7d"
}
```

`code` is the stable machine-readable error code and is safe to branch
on. `detail` is human-readable, redacted, and may change. `request_id`
correlates with server logs and audit events.

`/v1/health/live` reports process liveness. `/v1/health/ready` returns an
`application/problem+json` response with code `not_ready` when persistence is
unavailable, when any migration the API requires is missing from
`schema_migrations`, or when `ANVIL_CURSOR_SECRET` is unset or shorter than 16
characters. The server log names the cause. Requests receive an `X-Request-ID` header, including validation
and size-limit failures. On graceful shutdown, the API disposes its database
engine; a cancelled or failed request does not skip that lifecycle cleanup.

| HTTP | `code` | Meaning |
|---|---|---|
| 400 | `invalid_request` | Unknown field, bad type, invalid enum, out-of-range `limit`, malformed run or divergence cursor, malformed `Last-Event-ID`, unsafe suite YAML. |
| 400 | `invalid_cursor` | Malformed, tampered or filter-mismatched run-event cursor; any cursor on the single-page projects list. |
| 401 | `unauthenticated` | Missing or invalid API key, or a key not bound to the requested project. `WWW-Authenticate` header set. |
| 403 | `forbidden` | Key bound to the project but missing the required scope, or an import archive whose manifest names another project. |
| 404 | `not_found` | Resource absent or outside the caller's project scope, or no route matches the path. |
| 405 | `method_not_allowed` | The path exists but does not accept the method. `Allow` header set. |
| 409 | `conflict` | Duplicate idempotency key with a different payload; conflicting event identity/sequence (no partial insertion); invalid state transition (sealed run, finished job); an import whose run or artifact content already exists. |
| 409 | `resume_unavailable` | `Last-Event-ID` is a UUIDv7 that is not a stored event of the watched run. |
| 413 | `payload_too_large` | A documented size bound was exceeded. |
| 429 | `throttled` | Quota or rate limit; honor `Retry-After`. |
| 503 | `not_ready` | Readiness check failed because persistence is unavailable; or, on any operation, the database could not be reached or a statement ran past its time limit (`ANVIL_DB_STATEMENT_TIMEOUT_SECONDS`, see [architecture](architecture.md#storage-and-versioning)). A statement cancelled at its limit is rolled back; retry with the original idempotency key. `api/openapi.yaml` declares this as the shared `DatabaseUnavailable` response on every operation except `liveness` and `createProject`, which never open a database connection. |
| 500 | `internal` | Unexpected server fault; safe to retry idempotent requests. |

Failures are explicit: any unmatched or ambiguous replay fixture, missing
evidence or malformed input is an error, never a silent pass or a fallback
to production systems.

## Project-scoped access

Every project-scoped operation names its project in the path or in a
required `project_id` query parameter. A request without one fails with
`400 invalid_request`. The server authorizes the key against that project
before it reads the body or any resource.

A key belongs to exactly one project. The server looks the key up within
the requested project, so it gives the same answer in both of these cases:

- the key is valid but bound to a different project,
- the project does not exist.

Both return `401 unauthenticated` with `WWW-Authenticate: Bearer` and an
identical problem body apart from `request_id`. A caller therefore cannot
use status codes to learn whether another project exists. `403 forbidden`
means the key is bound to the requested project but lacks the scope.
Resources inside an authorized project that do not exist, or that
PostgreSQL row-level security hides, return `404 not_found`.

## Authentication and scopes

API keys are bearer tokens bound to a project and a scope set. Only the
key hash is stored; the secret is returned once at creation. A keyed retry
of `createApiKey` returns the same key without `secret`, because the
server never stores the secret; a client that lost it revokes the key and
creates another.

| Scope | Permits |
|---|---|
| `capture:write` | Create runs, ingest event batches, upload artifacts, seal runs. Cannot read or replay. A key with it may add only `metrics:read`. |
| `runs:read` | Read projects, runs, events, recordings, projections, comparisons; export and download recordings. |
| `replay:write` | Register agent versions, request re-executions, imports, comparisons. |
| `suites:write` | Create suites, compile versions, start suite runs. |
| `suites:read` | Read suite runs and reports. |
| `admin` | Manage project settings, API keys and deletions; read and cancel jobs. |
| `metrics:read` | Operator `/metrics`. |

Capture keys are intentionally write-only so a compromised agent host
cannot exfiltrate recordings or trigger execution.

When the deployment sets `ANVIL_OIDC_ISSUER`, `ANVIL_OIDC_AUDIENCE` and
`ANVIL_OIDC_JWKS_FILE`, any bearer credential without the `anv_` prefix is
verified as an RS256 JWT from that issuer. The JWT's `project_id` claim must
name the requested project, and its `sub` must match a `user` principal with
a grant on that project. `viewer` grants `runs:read` and `suites:read`;
`editor` and `owner` also grant `replay:write` and `suites:write`. OIDC never
grants `admin`, `capture:write` or `metrics:read`. A bad, expired or ungranted
JWT gets the same `401 unauthenticated` problem as an unknown API key. The
server re-reads the JWKS file on each request, so replacing it rotates keys
without a restart.
The server validates the entire stored scope set on every authorization,
rejecting invalid or mixed capture/read permissions even if a credential
was provisioned outside the API. Revoked and expired keys cannot authorize
requests. Rotation consists of creating a replacement key and then revoking
the old key; secrets are only returned when created.

## Retries and throttling

- Retry only idempotent operations (any `GET`, or any request carrying an
  `Idempotency-Key`). The server deduplicates by key.
- On `429`, wait at least the `Retry-After` seconds before retrying. Use
  exponential backoff with jitter for repeated throttling.
- On `5xx` or a network drop, retry with the same idempotency key; a
  replayed key returns the original result without repeating side effects.
- `409` means a real conflict (payload mismatch, conflicting event, state
  transition). Do not retry unchanged.

## Run metadata

`Run.agent_name`, `Run.adapter` and `Run.adapter_version` are always present
and are either a string or `null`. `null` means the run carries no such
metadata: it was written before migration `0003_run_metadata`, imported from
an archive whose events name no agent, or inserted without them. The server
never substitutes a placeholder, so a client must not read `null` as an agent
or adapter name. `createRun` still requires all three, so runs captured
through the API always have them.

## Pagination and event notifications

List endpoints use keyset pagination. A cursor is opaque, versioned and
authenticated by the server; it contains the resource scope, ordering key and
all filters used to create it. Clients must pass a cursor only to the same
resource query. A malformed, tampered or filter-mismatched cursor returns
`400`. The code is `invalid_cursor` for run events and `invalid_request` for
runs and comparison divergences. The projects list is a single page and
rejects any cursor with `invalid_cursor`. Results are ordered by a
deterministic key and the server fetches one extra row to decide whether
`next_cursor` is present, so inserts do not cause an item to appear on two
adjacent pages. Run events are ordered by `(stream_id, sequence, event_id)`;
runs by descending `id`. `limit` defaults to 100 and is capped at 500 for runs,
run events and divergences, and at 1000 for projects. A value outside that
range returns `400 invalid_request`.

`GET /runs` (and `GET /projects/{project_id}/runs`) filters by
`execution_state`, `capture_state` and `checkpoint_label`. `checkpoint_label`
keeps only runs with at least one `state.checkpoint` event whose payload
`label` equals it, such as `claude_code.flag` for Claude Code sessions flagged
with `/anvil-flag` ([claude-code-plugin.md](claude-code-plugin.md#flag-a-session-as-failed)).
It is 1 to 256 characters; anything else returns `400 invalid_request`.

`GET /runs/{run_id}/watch` returns `text/event-stream` and requires
`project_id`. Frames are ordered by server receipt time, then `event_id`. Each
frame uses the immutable capture `event_id` as its SSE `id`, the event type as
its SSE `event`, and the event's JSON `payload` as `data`; fetch the full event
from `GET /runs/{run_id}/events` when the envelope is needed. Clients
reconnect with `Last-Event-ID` to receive events strictly after that identity.

Errors are returned before the stream opens. A `Last-Event-ID` that is not a
UUIDv7 returns `400 invalid_request`. A well-formed UUIDv7 that is not a stored
event of the run returns `409 resume_unavailable`; the server never silently
skips to a later event, and the client must reconnect without the header to
replay from the start. Every stored event of the run remains resumable; there
is no shorter replay window.

The stream ends on its own once the run is no longer open and every stored
event has been sent. While idle it emits a `: keepalive` comment every two
seconds. Before each poll the server rechecks the API key, so a stream whose
key is revoked or expires ends without sending further frames within one poll
interval (two seconds while idle). It also checks for client disconnect before
each poll, so closing the connection or cancelling the request ends the
generator, and each poll returns its database connection before frames are
written. Nothing is held between polls.

## Idempotency

An `Idempotency-Key` is 8 to 128 characters from `[A-Za-z0-9_-]`. UUIDv7
is recommended. Keys are scoped to the project. When the server reads a
key, it stores the first response. A retry with the same key and an
identical payload returns that response. Reusing the key with a different
payload returns `409 conflict`. A malformed key returns `400`.

Each mutating operation handles retries in one of four ways.

| Operation | `Idempotency-Key` | Retry behavior |
|---|---|---|
| `createRun` | Required | Returns `201` with the same `id` and `stream_id`, and the run's current state rather than the first body (a retry after sealing starts shows `capture_state: sealing`). Changed payload is `409`. A retry after the run was deleted is `409 conflict`: the key is kept, but the run is gone. |
| `registerAgentVersion`, `exportRecording`, `createComparison`, `requestDeletion` | Required | Stored response replayed; changed payload is `409`. |
| `createApiKey` | Required | Stored response replayed without `secret`; changed payload is `409`. |
| `importRecording` | Optional | With a key, stored response replayed and a changed archive is `409`. Without a key, a repeat import is `409` because the run already exists. |
| `ingestEventBatch` | Not read | Deduplicated by event identity plus content hash. |
| `uploadArtifact` | Not read | Deduplicated by SHA-256 content hash within the project. |
| `sealRun` | Not read | Only an open run can be sealed. A repeat is `409`; poll the job from the first response. |
| `updateProject`, `revokeApiKey`, `cancelJob` | None | Naturally idempotent: repeating the request converges on the same state. |

`requestDeletion` also converges without a key match: a second deletion of
the same target under a new key returns the existing deletion job.

Event ingestion is idempotent by event identity plus content hash.
Identical events in a retried batch are acknowledged as duplicates without
re-insertion. Any conflicting event identity or sequence fails the whole
batch with `409`. Batches are atomic, never partial.

## Asynchronous jobs, cancellation and cleanup

Long-running work (sealing, export, re-execution, comparison, suite
runs, deletion) returns `202` with a job handle (`job_id`, `job_url`,
`status`). `job_url` is `/v1/projects/{project_id}/jobs/{job_id}`; poll it
until a terminal state (`succeeded`, `failed`, `cancelled`). A deletion's
`202` also carries `deletion_id`, which `getDeletion` takes, and a `Location`
header holding `job_url`. The deletion's `audit_event_id` is `null` until it
has run. Verified import
and the recording archive download are synchronous. They return `201` and
`200` and create no job.

An `admin` key can read every job. The key that queues a job can read its
status when its scope creates that job: `capture:write` can read `seal`,
`runs:read` can read `export`, `replay:write` can read `import`,
`reexecution` and `comparison`, and `suites:write` can read `suite_run`.
Other job kinds remain admin-only. Cancel with
`POST /v1/jobs/{id}:cancel?project_id=...`, which returns `id`, `kind`,
`status`, `outcome`, `attempts` and `created_at`:

- A queued job becomes `cancelled` at once.
- A running job becomes `cancelling`. Its worker finishes the cancel, or
  lease recovery marks it `cancelled` when the lease expires.
- Repeating cancel returns `200` with the current state.
- Cancelling a `succeeded` or `failed` job is a `409` conflict and leaves
  the job unchanged.
- The supervisor terminates the runner (target: 10 seconds) and always
  reclaims resources — container, Unix socket, fixture mounts, job lease —
  on cancellation, failure or timeout. Cleanup is the supervisor's duty,
  never the caller's.
- A worker owns a lease with a unique token and must heartbeat before the
  lease expires. Expired leases are recovered with `outcome: interrupted`;
  work is retried up to its attempt limit, then fails explicitly. A stale
  worker cannot heartbeat or complete a reassigned job.

The runner protocol applies the same rules: `Cancel` stops the runner,
which must reply `RunnerFinished(CANCELLED)`; the supervisor then closes
the socket and releases the sandbox.

## Safety invariants (REST)

- Playback endpoints (`GET /recordings/...`, projection) are read-only and
  never schedule execution or broker calls.
- Re-execution only references immutable, pre-registered artifacts:
  digest-pinned OCI images (mutable tags are rejected), recorded
  recordings, checked fixtures and validated fault plans.
- No request body or protocol message carries arbitrary commands, URLs,
  host paths, environment variables or credentials. Original tools never
  run in any replay mode.
