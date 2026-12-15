# Recorded re-execution

The Python `anvil_server.replay` package provides a **strict fixture resolver**
and an **in-memory OCI environment approval inventory**. Neither runs agent
code. `anvil_server.reexecutions` uses the resolver to re-execute a
registered agent version against a recording in the isolated runner, as a
job. Recorded playback remains separate: it projects events without
re-executing agents.

## Re-execution jobs

`POST /v1/reexecutions?project_id=` (`replay:write`, `Idempotency-Key`
required) stores the request with a `reexecution` job in one transaction and
returns `202` with `Location: /v1/projects/{project_id}/reexecutions/{id}`.
`GET` on that location (`runs:read`) joins the job status and, once an attempt
has run, a `manifest` built from the latest attempt evidence.

The worker builds strict fixtures from the recording: each `model.requested`
or `tool.requested` event is paired with the next completion in the same
invocation. Model completions need `usage`, tool requests need
`arguments_schema_digest`, and every payload must be replay-safe and
unredacted. Streamed chunks, recorded failures and unpaired calls fail the job
before any container starts. The runner receives only the fixture manifest
(paths, ordinals and hashes) in `RunnerConfig.fixtures_manifest`, launches
with no network, a read-only root, no capabilities, the deny-by-default
profile in `deploy/containers/runner-seccomp.json` (Docker's default
allowlist without `mount`, `umount2`, `ptrace`, `bpf`, `setns`, `unshare` or
`keyctl`, and `clone` without namespace flags) and the supervisor socket as
its only channel. Every model and tool request is answered from the fixtures
or fails the attempt. A request that does not match the recording, or recorded
calls the agent never made, fail it with `failure_code: fixture_mismatch`, which
suite runs treat as a regression. Other runner failures are `runner_error`.

The supervisor counts the calls and tokens it served. Those counts, not the
agent's own, are checked against the budgets and stored in `attempt_evidence`
with the fixture session's evidence (`consumed`, `provider_calls`). Recorded
mode spends nothing. The worker needs `ANVIL_RUNNER_SECCOMP_PROFILE` (an
absolute path) and root, to hand the socket directory to the sandbox user;
`ANVIL_RUNNER_SOCKET_ROOT` overrides the temporary directory for sockets.

Limits today: only `model_mode: recorded` without a fault plan, provider
profile or initial state is accepted, and the runner's events are not stored
as a candidate run, so `candidate_run_id` is `null`.
`deploy/containers/runner.Dockerfile` packages a deterministic example agent
(`deploy/containers/runner/`) that replays a single invocation. The Python SDK
currently redacts any key containing `token`, which includes
`usage.input_tokens` and `generation.max_output_tokens`, so SDK-captured model
calls are not yet replay-safe; the end-to-end test captures through the
server's ingest path.

## Coverage and remaining work

| Issue | Delivered scope | Not delivered here |
|---|---|---|
| ANVIL-039 (#47) | Canonical tool arguments, tool/schema identity, explicit causal paths, ordered single consumption, missing/repeated/reordered/ambiguous rejection, wired into the runner supervisor | Fixture paths for parallel branches of a real adapter |
| ANVIL-038 (#46) | Project-bound immutable approved metadata IDs, digest-pinned image references, raw OCI manifest/config verification, lock hash, adapter and exact entrypoint binding | Persistent authorized approval API, image pulls, verification of layer contents, runtime platform compatibility |
| ANVIL-040 (#48) | Exact complete model-request matching, captured completions/errors/streams, zero provider capability; agent code re-executed in the isolated runner with every call served from fixtures (#188) | Streamed responses and recorded errors through the runner; a real ADK agent in the runner |
| ANVIL-037 (#45) | Supervisor with no network, read-only root, dropped capabilities, seccomp and a narrow UDS; real-container DNS, HTTP, metadata, host-file and privilege probes in CI | Image layer verification |
| ANVIL-041 (#49) | Non-recorded modes rejected by the offline session and the API | Opt-in broker, allowlists, secret isolation, live token/cost budgets, Retry-After |
| ANVIL-042 (#50) | Durable attempts under job leases, supervisor-counted resources and fixture evidence in `attempt_evidence` | Candidate trace sealing |

The `Runner isolation` workflow runs the policy, supervisor and container
probe tests, the end-to-end re-execution test and the latency benchmark on a
GitHub-hosted runner with Docker. The public OpenAPI, event JSON schemas and
runner protobuf are unchanged.

## Strict fixture interface

```python
from anvil_server.replay import Fixture, FixtureSession

request = {
    "tool_name": "inventory.lookup",
    "schema_digest": "sha256:" + "a" * 64,
    "arguments": {"sku": "ABC"},
}
fixture = Fixture.create(
    kind="tool",
    path=("root", "inventory-branch"),
    ordinal=0,
    request=request,
    response={"status": "completed", "result": {"available": True}},
)
with FixtureSession([fixture], fixture_version="1") as session:
    response = session.resolve(
        request_id="unique-request-id",
        kind="tool",
        path=("root", "inventory-branch"),
        ordinal=0,
        request=request,
    )
    evidence = session.finish()
```

`Fixture.create` snapshots requests and responses into immutable shared
RFC 8785 canonical bytes. The session revalidates even directly constructed
dataclasses. Unknown fields in typed request/response envelopes are rejected;
arguments, completion bodies and individual chunks remain opaque JSON data.
Unsupported canonical values (non-finite numbers, unsafe integers, invalid
Unicode, cycles) fail explicitly. No normalizer, fuzzy matching, callable,
URL fetcher or production fallback is accepted.

The trusted supervisor must derive logical paths from recorded causality, not
let a runner choose another branch's identity. Calls in one path have a shared
zero-based ordinal queue across tool and model calls. Distinct paths can
interleave independently. Identical parallel requests require distinct paths;
multiple fixtures with the same path/ordinal are ambiguous and rejected. Do
not invent identities to resolve ambiguous recorded evidence. Fixtures must
come from complete, authorized, replay-safe evidence; the component does not
authenticate recordings, derive paths, or override redaction/replay eligibility.

Tool requests require exactly `tool_name`, `schema_digest` (`sha256:<64 hex>`)
and `arguments`. A response is either `{"status": "completed", "result": ...}`
or `{"status": "error", "error": {"type": "...", "message": "..."}}`.

Model requests require exactly `model`, ordered `messages` (`role`, `content`),
ordered `tools` (`name`, `schema_digest`), `system_instruction`, and `generation`.
All generation settings are compared exactly as canonical JSON; no default
settings are silently supplied. Model responses are:

- `completed`: `response`, `input_tokens`, `output_tokens`;
- `stream`: ordered `chunks` (`chunk_index`, `chunk`) and the same usage fields;
- `error`: recorded `error` with `type` and `message`.

Chunk indices must be contiguous from zero. Captured opaque chunks are returned
unchanged, never synthesized, concatenated or sent to a provider. All responses
are detached copies. A recorded error is returned as recorded data and consumes
its fixture; a matching/integrity error raises `ReplayError`.

The version-1 manifest hash includes the mode, version, sorted path/ordinal,
kind and canonical request/response hashes. Fixture input order cannot change
it. `finish()` rejects unused fixtures and otherwise returns version, strict
policy, manifest SHA-256, consumption count and this component's provider-call
count (always zero). This is not a candidate run manifest or evidence that the
agent itself made no external calls.

## Environment approval interface

`AgentEnvironment.create(image=..., manifest=..., config=..., lock=...,
entrypoint=(...), adapter=..., adapter_version=...)` requires:

- a fully qualified repository reference pinned with `@sha256:<64 hex>`,
  without a mutable tag;
- raw OCI image-manifest bytes whose SHA-256 matches that reference;
- raw Linux image-config bytes matching the manifest's config digest and size;
- pinned supported OCI layer descriptors, with no external URLs or inline data;
- nonempty lock metadata and explicit arguments matching OCI `Entrypoint + Cmd`.

OCI indexes, Docker media types, non-Linux configs, malformed/duplicate JSON
fields, absent metadata and digest mismatches fail explicitly. Registry support
is intentionally narrower than the full OCI specification. Layer bytes are
not supplied or verified here: a future launcher must verify every blob before
execution and enforce platform, mounts, environment, network and privilege
policy independently. Image metadata can contain secrets; callers must apply
capture/secret policy and must not log raw configuration.

The environment ID hashes versioned image/config/lock digests, entrypoint,
adapter and adapter version. A trusted host calls
`EnvironmentRegistry(project_id).approve(project_id, environment)` and gets
this ID. `resolve(project_id, environment_id, image=image)` requires an approved
ID and the exact image reference. Different lock/adapter metadata creates a
different ID. Immutable objects cannot be overwritten by changing a digest's
contents. This inventory is not an authorization system; project permission,
approval audit, persistence and revocation policy remain caller responsibilities.
It never resolves registry URLs or pulls images.

## Failures, cancellation and resource ownership

`ReplayError.code` is the stable machine-readable failure; its message contains
no recorded payload. Relevant codes include `FIXTURE_MISSING`,
`FIXTURE_REORDERED`, `FIXTURE_CONSUMED`, `REQUEST_REPEATED`,
`AMBIGUOUS_FIXTURE`, `FIXTURE_MISMATCH`, `FIXTURES_UNCONSUMED`,
`UNSUPPORTED_VERSION`, `LIVE_MODE_DISABLED`, `MANIFEST_MISMATCH`,
`CONFIG_MISMATCH`, `ENVIRONMENT_UNAPPROVED`, and `PROJECT_MISMATCH`.
Errors must propagate to the attempt owner; never retry a failed session or
fall back to execution. Raw recorded errors and response data are untrusted
payloads, not logging-safe messages.

Matching and consumption are serialized by a lock. Cancellation uses the same
lock, so an already resolving finite call either finishes first or observes
cancellation; no partial consumption races occur. A match failure aborts and
clears the session. `finish`, `cancel`, `close`, and context exit release stored
requests, responses and consumption indexes. Terminal sessions reject reuse.
A new attempt needs a new session. Caller exceptions also close context-owned
sessions. Registry `close()` clears its inventory; callers own the lifetime
and any persistent backing store. Neither component owns sockets, containers,
workers or provider requests to cancel.

Limits: 10,000 fixtures, 8 MiB per canonical request/response, 64 MiB retained
fixture bytes, 64 path components, bounded identity strings, 1 MiB per raw OCI
metadata/lock object. These are component bounds, not replay wall-time or token
budgets. Inputs are already decoded in-memory values; enforce transport limits
before decoding untrusted input.

## Local verification

From the repository root with the server test extras installed:

```sh
python -m pytest -q server/tests/test_replay_fixtures.py server/tests/test_replay_registry.py server/tests/test_canonical.py
python -m pytest -q server/tests
```

Tests exercise strict request/response shapes, immutable copies, canonical
numbers/Unicode, reordered and repeated calls, independent branches, concurrent
duplicate consumption, incomplete streams, registry mismatches, cancellation,
cleanup and absence of process/network/provider capabilities.
`server/tests/test_reexecutions.py` runs the runner entrypoint against the real
supervisor over a socket pair, without a container. PostgreSQL tests require
their separately configured integration database. The end-to-end test and the
latency benchmark need Docker, root and the pinned runner image; the
`Runner isolation` workflow shows the exact setup.
