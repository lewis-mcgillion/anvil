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
  payloads fail with `413` and no partial writes.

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

`/v1/health/live` reports process liveness. `/v1/health/ready` fails with a
problem response when persistence is unavailable. Requests receive an
`X-Request-ID` header, including validation and size-limit failures. On
graceful shutdown, the API disposes its database engine; a cancelled or
failed request does not skip that lifecycle cleanup.

| HTTP | `code` | Meaning |
|---|---|---|
| 400 | `invalid_request` | Unknown field, bad type, invalid enum, out-of-range `limit`, malformed run or divergence cursor, malformed `Last-Event-ID`, unsafe suite YAML. |
| 400 | `invalid_cursor` | Malformed, tampered or filter-mismatched run-event cursor; any cursor on the single-page projects list. |
| 401 | `unauthenticated` | Missing or invalid API key. `WWW-Authenticate` header set. |
| 403 | `forbidden` | Authenticated but missing the required scope. |
| 404 | `not_found` | Resource absent or outside the caller's project scope. |
| 409 | `conflict` | Duplicate idempotency key with a different payload; conflicting event identity/sequence (no partial insertion); invalid state transition (sealed run, finished job). |
| 409 | `resume_unavailable` | `Last-Event-ID` is a UUIDv7 that is not a stored event of the watched run. |
| 413 | `payload_too_large` | A documented size bound was exceeded. |
| 429 | `throttled` | Quota or rate limit; honor `Retry-After`. |
| 500 | `internal` | Unexpected server fault; safe to retry idempotent requests. |

Failures are explicit: any unmatched or ambiguous replay fixture, missing
evidence or malformed input is an error, never a silent pass or a fallback
to production systems.

## Authentication and scopes

API keys are bearer tokens bound to a project and a scope set. Only the
key hash is stored; the secret is returned once at creation.

| Scope | Permits |
|---|---|
| `capture:write` | Create runs, ingest event batches, upload artifacts, seal runs. Cannot read or replay. |
| `runs:read` | Read projects, runs, events, recordings, projections, jobs, comparisons; export recordings. |
| `replay:write` | Register agent versions, request re-executions, imports, comparisons, job cancellation. |
| `suites:write` | Create suites, compile versions, start suite runs. |
| `suites:read` | Read suite runs and reports. |
| `admin` | Manage projects, API keys and deletions. |
| `metrics:read` | Operator `/metrics`. |

Capture keys are intentionally write-only so a compromised agent host
cannot exfiltrate recordings or trigger execution.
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
seconds. The server checks for client disconnect before each poll, so closing
the connection or cancelling the request ends the generator, and each poll
returns its database connection before frames are written. Nothing is held
between polls.

## Idempotency

Creating resources requires an `Idempotency-Key` header (8–128 chars,
`[A-Za-z0-9_-]`; UUIDv7 recommended). The first request's response is
stored; retries with the same key and identical payload return that
original response; reusing the key with a different payload returns `409`.

Event ingestion is additionally idempotent by event identity plus content
hash: identical events in a retried batch are acknowledged as duplicates
without re-insertion, and any conflicting event identity or sequence
fails the whole batch with `409` — batches are atomic, never partial.

## Asynchronous jobs, cancellation and cleanup

Long-running work (sealing, export, import, re-execution, comparison,
suite runs, deletion) returns `202` with a job handle
(`job_id`, `job_url`, `status`). Poll `GET /jobs/{id}` until a terminal
state (`succeeded`, `failed`, `cancelled`).

Cancel with `POST /jobs/{id}:cancel`:

- Cancellation is asynchronous and idempotent: the job moves to
  `cancelling`, then `cancelled`; repeating cancel returns `200`.
- Cancelling a finished job is a `409` conflict.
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
