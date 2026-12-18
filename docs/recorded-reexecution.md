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
(`deploy/containers/runner/`) that replays a single invocation. The end-to-end
test captures through the server's ingest path. Model calls captured with the
Python SDK are replay-safe too: its redaction keeps usage counts and generation
limits (`usage.input_tokens`, `usage.output_tokens`,
`generation.max_output_tokens`) and scrubs credential keys such as `token` and
`access_token`. Three things are still needed. The SDK copies no request,
response, tool arguments or result unless its `RedactionPolicy` allows them, so
a replayable capture allows `/request`, `/response`, `/arguments` and
`/result`. `RunCapture.model_completed` records no usage, which a fixture
requires, so record the completion with
`run.emit("model.completed", {"model": ..., "response": ..., "usage": ...})`.
And `RunCapture.tool_requested` records no `arguments_schema_digest`, which a
tool fixture also requires (without it the run is refused with "Recorded call
cannot become a strict fixture"), so record the request with
`run.emit("tool.requested", {"tool_name": ..., "arguments": ...,
"arguments_schema_digest": ...})`, the digest as `docs/sdk.md` defines it.
`server/tests/test_reexecutions.py::test_runner_replays_a_run_captured_with_the_python_sdk`
captures the example agent with the SDK, applies the server's capture policy
and replays it through the runner protocol and supervisor, without a
container.

## Coverage and remaining work

| Issue | Delivered scope | Not delivered here |
|---|---|---|
| ANVIL-039 (#47) | Canonical tool arguments, tool/schema identity, explicit causal paths, ordered single consumption, missing/repeated/reordered/ambiguous rejection, wired into the runner supervisor | Fixture paths for parallel branches of a real adapter |
| ANVIL-038 (#46) | Project-bound immutable approved metadata IDs, digest-pinned image references, raw OCI manifest/config verification, lock hash, adapter and exact entrypoint binding | Persistent authorized approval API, image pulls, verification of layer contents, runtime platform compatibility |
| ANVIL-040 (#48) | Exact complete model-request matching, captured completions/errors/streams, zero provider capability; agent code re-executed in the isolated runner with every call served from fixtures (#188) | Streamed responses and recorded errors through the runner; a real ADK agent in the runner |
| ANVIL-037 (#45) | Supervisor with no network, read-only root, dropped capabilities, seccomp and a narrow UDS; real-container DNS, HTTP, metadata, host-file and privilege probes in CI | Image layer verification |
| ANVIL-041 (#49) | Non-recorded modes rejected by the offline session and the API | Opt-in broker, allowlists, secret isolation, live token/cost budgets, Retry-After |
| ANVIL-087 (#345) | MCP fixture server generated from a sealed, payload-attested, eligible recording; strict matching through the shared session; explicit mismatch kinds; network canary and pinned-SDK end-to-end test | Recorded tool errors; per-subagent branches (Claude Agent SDK captures that seal eligible: #451) |
| ANVIL-042 (#50) | Durable attempts under job leases, supervisor-counted resources and fixture evidence in `attempt_evidence` | Candidate trace sealing |

The `Runner isolation` workflow runs the policy, supervisor and container
probe tests, the end-to-end re-execution test and the latency benchmark on a
GitHub-hosted runner with Docker. The public OpenAPI, event JSON schemas and
runner protobuf are unchanged.

## MCP fixture server

`anvil_server.mcp_fixtures` generates an MCP server from a recording, so a
re-executed agent whose MCP configuration is replaced under the same server
name gets the recorded tool results and never reaches the original server
(see "Substitution boundaries" in [claude-agent-sdk.md](claude-agent-sdk.md)).

```python
from anvil_server.mcp_fixtures import (generate_mcp_fixture_server, replay_cli_arguments,
                                       replay_sdk_options)

generated = generate_mcp_fixture_server(
    archive,                      # bytes of a recording export (.anvil)
    server_name="inventory",
    tools=[{"name": "lookup", "description": "...", "inputSchema": {...}}],
    directory=attempt_dir,
)
# SDK:
options = ClaudeAgentOptions(**replay_sdk_options(agent_mcp_servers, [generated]), model=..., tools=[])
# CLI:
command = ["claude", "-p", prompt, *replay_cli_arguments(agent_mcp_servers, [generated])]
# Then read generated.evidence_path.
```

Running through `replay_sdk_options` or `replay_cli_arguments`, unchanged, is
the required way to run a replay. Substitution covers only the servers it is
given. Claude Code also loads MCP servers from user scope, a project
`.mcp.json`, settings files and plugins, under any name, and contacts them at
session start. The helpers return the substituted servers together with
`setting_sources=[]` and `strict_mcp_config=True` (CLI: `--setting-sources=`
and `--strict-mcp-config`), which exclude all of those. Do not set
`mcp_servers`, `setting_sources`, `strict_mcp_config`, `skills` or `plugins`
(CLI: `--mcp-config`, `--setting-sources`, `--plugin-dir`) anywhere else.

Generation is server-side. It verifies the archive with the function
`POST /imports:verified` uses, `bundles.verify_importable_recording`:
manifest and event integrity, resealed evidence, and the second-pass policy
check, which refuses an archive holding any value the server's redaction
policy would change (`RECORDING_POLICY_REFUSED`), because ingest would have
redacted it and sealed the recording ineligible. It then accepts only a manifest of schema version 2, which attests each
event's payload, with `capture_completeness: sealed_complete` and
`replay_eligibility: eligible`. It pairs the server's recorded calls with the
same `recorded_fixtures` re-execution uses, so every call must be replay-safe,
unredacted, carry `arguments_schema_digest` and end in `tool.completed`. A
server's calls are those named `mcp__<server>__<tool>` (Claude Code's naming;
`tool_prefix` overrides it). Other tools' calls belong to other servers. The
`tools` are the agent version's MCP tool declarations: a recording holds only
each call's schema digest, and the production server is never asked for its
list. A recorded tool without a declaration fails generation. Refusals raise
`McpFixtureError` with `RECORDING_INVALID`, `RECORDING_POLICY_REFUSED`, `RECORDING_NOT_ATTESTED`,
`RECORDING_NOT_REPLAYABLE`, `TOOL_UNDECLARED`, `INVALID_TOOLS` or
`INVALID_SERVER_NAME`.

The generator writes `<server>.mcp-fixtures.json` (mode 0600, created
exclusively) and returns a stdio configuration that runs this interpreter in
isolated mode (`-I`) and loads `anvil_server` from its own directory by
explicit path, leaving `sys.path` as `-I` sets it, so nothing installed beside
the package (a stdlib-named backport in site-packages, say) shadows the
standard library. `anvil_schema`, which holds the shared canonical form and
schema digest, is bound to the directory the generator imported it from, as a
bare package: only its standard-library `canonical` module is loaded, never
its `__init__` or the `jsonschema` validators. It runs `anvil_server.mcp_fixture_server`, pinned to the plan's fixture manifest
SHA-256. A plan changed on disk does not start (`MANIFEST_MISMATCH`).
`substitute_mcp_servers` returns the configuration for every configured
server without reading the production entries, and refuses a configured
server that has no fixture server (`SERVER_NOT_SUBSTITUTED`), so nothing in
that mapping falls back to production; the replay helpers above build on it. Serving needs only the standard library: the handler
(`anvil_server.replay.mcp`) opens no socket and starts no process.

Matching is the strict fixture session below, unchanged. Every call to one
server shares the logical invocation path `("mcp", <server>)`, ordinals
follow recorded request order, and the request is the canonical tool name,
schema digest (SHA-256 of the RFC 8785 `inputSchema` the server declares,
`anvil_schema.canonical.tool_schema_digest`, the same function capture
adapters record `arguments_schema_digest` with) and
arguments. Claude Code passes no caller path over MCP, only
`_meta["claudecode/toolUseId"]`, which becomes the request identity, so calls
from subagents share the branch and parallel calls must arrive in recorded
order. The server only chooses which recorded ordinal a call claims (the first
identical unconsumed one, else the last identical consumed one, else the next);
the session decides whether it is served. The first refusal aborts the session.
The agent gets a JSON-RPC error `-32000` with
`data.anvil_replay_mismatch = {kind, code, tool, position}` and no recorded
payload:

| Kind | When | Code |
|---|---|---|
| `unmatched` | A tool the recording does not hold next, an undeclared tool, a call after the last recorded one | `FIXTURE_MISMATCH`, `TOOL_UNDECLARED`, `FIXTURE_MISSING` |
| `reordered` | A later recorded call made early | `FIXTURE_REORDERED` |
| `repeated` | A served call made again, or a reused tool use identity | `FIXTURE_CONSUMED`, `REQUEST_REPEATED` |
| `changed_arguments` | The expected tool with other canonical arguments | `FIXTURE_MISMATCH` |
| `schema_changed` | The expected tool under another declared schema | `FIXTURE_MISMATCH` |
| `session_aborted` | Any call after a refusal | `SESSION_ABORTED` |
| `unconsumed` | Recorded calls never made, at close | `FIXTURES_UNCONSUMED` |

A recorded `CallToolResult` is served unchanged, a recorded list of content
blocks becomes its `content`, and any other value is one text block (a string
as recorded, anything else as RFC 8785 JSON). The server writes
`<server>.mcp-evidence.json` after every call and when stdin closes or it gets
SIGTERM: `status` (`running`, `finished`, `mismatch`, `unconsumed`), served and
recorded counts, the mismatches, the fixture manifest hash and, when finished,
the session evidence. Only `finished` means the agent made exactly the recorded
calls; the attempt owner must fail on anything else, because Claude Code hands
the error to the model and the run itself can still end `success`.

Limits: recorded tool failures and errors are not served (generation fails).
Calls must arrive in recorded order across the whole server. A Claude Agent
SDK adapter capture seals eligible only for an MCP-only run with every
built-in tool disabled (see "Replay eligibility" in
[claude-agent-sdk.md](claude-agent-sdk.md#replay-eligibility));
`tests/test_claude_capture_replay.py` captures one, seals, exports and replays
it through this generator. `tests/test_mcp_fixture_replay.py` runs the pinned SDK
with `replay_sdk_options`, and its bundled CLI with `replay_cli_arguments`, against a recording sealed by `sealing.seal` and
exported with `export_bundle`. It shows the agent receiving the recorded
result, an explicit `changed_arguments` mismatch, and network canaries:
MCP-over-HTTP endpoints on 127.0.0.1 that fail the test if any connection
reaches them. They are configured as the agent's own `inventory` server and,
in user scope and in a project `.mcp.json`, under the same name, under a name
of each scope's own and under a name differing only in case. Control runs
reach the agent's canary without substitution, and the other-name and
case-different canaries when `setting_sources` and `strict_mcp_config` are
left unset. Either option alone also excluded them in a manual run; the
helpers set both, and a unit test pins that.

These tests skip when `ANVIL_CLAUDE_AGENT_SDK_PYTHON` is unset, and when the
driver exits 77 in that Python: `claude-agent-sdk` is missing or not 0.2.197,
or its wheel has no bundled CLI for the platform or bundles one other than
2.1.350. No CI job sets the variable, so in CI they always skip, and a
substitution regression there is caught only by the unit tests in
`server/tests/test_mcp_fixtures.py`. Run them by hand with the adapter's lock
installed, isolated (fresh `HOME` and `CLAUDE_CONFIG_DIR`, no network).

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
