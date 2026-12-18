# Claude Agent SDK and Claude Code: capture adapter and interception spike

The package lives in `adapters/claude-agent-sdk` (`anvil-claude-agent-sdk`,
adapter version `0.1.0`, Apache-2.0). It holds the capture adapter
(`anvil_claude_agent_sdk`, see [Capture adapter](#capture-adapter)) and the
interception spike tests (ANVIL-085). The tests drive the **real
`claude-agent-sdk==0.2.197`** package and the **real `claude` binary**, not an
imitation of either. The tested matrix is pinned in
`adapters/claude-agent-sdk/requirements.lock`. The tests skip other versions
with a reason, rather than assume they behave the same, and the adapter raises
`Ineligible` on import for any other SDK or bundled CLI version.

Verified versions:

| Component | Version | How it is run |
|---|---|---|
| `claude-agent-sdk` (Python) | `0.2.197` | SDK tests, Python 3.12.3, Linux x86-64 |
| Claude Code bundled in that wheel | `2.1.350` | Started by the SDK (`_bundled/claude`) |
| Claude Code CLI, standalone | `2.1.348` | CLI tests, `claude` on `PATH` or `ANVIL_CLAUDE_CLI` |

The CLI tests use only the standard library, so they also run on the repository's
Python 3.13 `.venv`. No CI workflow runs this suite yet, and `scripts/verify.sh`
does not collect `adapters/`.

Licensing: `claude-agent-sdk` declares MIT, and its README says use of the SDK is
governed by Anthropic's Commercial Terms. The `claude` binary, bundled or
standalone, is not open source. Only the adapter package depends on them.
Neither is a server or capture SDK runtime dependency.

## Installation and offline conformance

From the repository root, with `uv` available:

```sh
uv venv --python 3.12 .venv-casdk
uv pip sync --python .venv-casdk/bin/python adapters/claude-agent-sdk/requirements.lock
uv pip install --python .venv-casdk/bin/python --no-deps -e ./sdk/python -e adapters/claude-agent-sdk
.venv-casdk/bin/python -m pytest -q adapters/claude-agent-sdk/tests
```

The capture tests also need the Python capture SDK (`anvil`, the `sdk` extra),
installed beside the lock as above. Without `claude-agent-sdk` the four SDK
spike tests, the 22 capture tests and the 11 replay eligibility tests skip.
Without a `claude` binary the
seven CLI tests skip. A missing or unpinned CLI or SDK is the only reason a test
skips. Neither needs provider credentials or network beyond `127.0.0.1`. Every
CLI run and every SDK query is bounded at 180 seconds, so a stalled `claude`
fails the test instead of hanging the suite:

- `tests/scripted_model.py` is a standard-library HTTP server that speaks enough of
  the Anthropic Messages API to return scripted assistant turns. It sends a
  `tool_use` first, then a final text once a `tool_result` is present. Claude Code
  sends every model call as `POST /v1/messages?beta=true` with `stream: true`, so
  the stub answers with server-sent events. `ANTHROPIC_BASE_URL` points at it and
  `ANTHROPIC_API_KEY` is a dummy value.
- Each run gets a fresh `HOME` and `CLAUDE_CONFIG_DIR` and an explicit
  environment. Nothing is inherited from the caller. The SDK merges the parent's
  `os.environ` into the CLI's environment (`ClaudeAgentOptions.env` only adds to it
  and overrides it), so the SDK tests empty `os.environ` first.
- `HTTPS_PROXY` and `HTTP_PROXY` point at a local proxy that records every request
  and refuses it. If a run records a non-local attempt, the test fails and names
  the hosts. With `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` no attempt was
  recorded. Without that variable, Claude Code 2.1.348 made several
  `CONNECT api.anthropic.com:443` attempts in every run (four or five per run in
  the spike's reruns), even though `ANTHROPIC_BASE_URL` was local. The proxy
  refused them, and every test failed.
- `ENABLE_TOOL_SEARCH=false` is required. Without it MCP tools are deferred behind
  `ToolSearch` and are missing from the first request's tool list.

The fatal side-effect canary has two forms. One is a stdio MCP server in
"production" mode, whose `lookup` tool writes a marker file and exits with status
70. The other is the built-in `Bash` tool running `touch <marker>`. The canary's
failure does not fail the run. The model receives
`tool_result` `"Connection closed"` with `is_error: true`, and the run still ends
`subtype: success`. Only the marker file shows that the canary ran, so the tests
check the marker and never the run outcome.

## Capture adapter

`anvil_claude_agent_sdk.capture.ClaudeCapture` records one Claude Agent SDK
conversation into an active capture SDK run. Every event goes through
`RunCapture.emit`, so the client's `RedactionPolicy` runs before the exporter,
spool or transport sees anything.

```python
from anvil import AsyncAnvilClient, RedactionPolicy
from anvil_claude_agent_sdk import ADAPTER_VERSION
from anvil_claude_agent_sdk.capture import ClaudeCapture

policy = RedactionPolicy(allow=("/content", "/arguments", "/result", "/request", "/response"),
                         patterns=(r"customer-secret-[A-Za-z0-9]+",))
async with AsyncAnvilClient(endpoint, api_key, project_id=project_id, redaction=policy) as client:
    async with client.run("support-agent", adapter="claude-agent-sdk",
                          adapter_version=ADAPTER_VERSION) as run:
        capture = ClaudeCapture(run)
        async for message in capture.query(prompt=prompt, options=options):
            ...  # the same messages claude_agent_sdk.query yields
    await client.flush(10)
```

For `ClaudeSDKClient`, enter `capture.instrument(options)`, build the client
from the options it yields, and pass every received message to
`capture.observe(message)`.

Sources, all passive:

| Source | Events |
|---|---|
| Model relay: a stdlib HTTP server on `127.0.0.1`. `instrument` points `ANTHROPIC_BASE_URL` in the options' `env` at it (`http://127.0.0.1:<port>/<random token>`) and forwards to the previous base URL (from `options.env`, then the process environment, else `https://api.anthropic.com`) | `model.requested` (the complete Messages request body, `provider: "anthropic"`), one `model.chunk` per stream event, `model.completed` (the message assembled from the stream, and `usage`), `model.failed` (HTTP error status, `error` stream event, truncated stream, unreachable upstream, cancellation, or a capture failure after the request was recorded) |
| SDK hook callbacks, appended after the caller's own matchers. They return `{}`, which is no decision | `tool.requested`, `tool.completed` and `tool.failed` for built-in and MCP tools (`PreToolUse`, `PostToolUse`, `PostToolUseFailure`), and the user prompt as `message.created` (`UserPromptSubmit`) |
| SDK message stream | `message.created` for assistant and user or tool turns, `state.checkpoint` labelled `claude-agent-sdk.session` (from the `init` message) and `claude-agent-sdk.result` (from `ResultMessage`). `task_started` emits no event; it only maps a subagent to its `Agent` call |

The relay forwards request and response bodies unchanged and only reads them.
Forwarding never depends on the capture's result: every capture step
(decoding, parsing, assembling, calling the capture) runs under a guard that
records a failure in `capture.errors`. For a stream, the relay copies each
upstream line to the client before the capture reads it. For a whole
(non-streamed or error) response, it reads the body, records it, then writes
it to the client, so the capture is complete before the client can act. The
capture can delay that write by its own processing time (redaction and schema
validation, done under a lock shared with other calls), but it never changes
the bytes.
Request headers, credentials included, go upstream and are never recorded. It
forwards other paths, such as `count_tokens`, without recording them. It is not
a byte-identical proxy at the HTTP layer: it sends `Accept-Encoding: identity`
so it can parse the stream, drops hop-by-hop, length and `Content-Encoding`
headers, forwards a chunked request body with a `Content-Length`, and adds its
own `Server` and `Date` headers. An upstream that compresses despite
`identity` would reach the client undecodable. Claude Code 2.1.350 and
the Anthropic API do neither. The relay binds `127.0.0.1` only, and the random
path token in its URL keeps other local users from injecting calls into the
capture: a request without the token gets a 404 and never reaches upstream.

Invocations and logical paths. Every model and tool call gets its own SDK
invocation: request, chunks and terminal event share it, and no two calls share
one. `capture.invocations()` returns, apart from the closed v1 envelope, each
invocation's logical path, kind, status (`requested`, `completed`, `failed`,
`cancelled`, `abandoned`) and SDK identifiers. Paths start at `root`. A tool
call adds `<tool name>:<tool_use_id>`. A subagent's calls sit under the path of
the `Agent` call that started it, so nested subagents nest. Each agent numbers
its own model calls `model.0`, `model.1` and so on. The relay attributes a model
call to a subagent by the `x-claude-code-agent-id` request header, and the
adapter maps an agent id to its `Agent` call from the `task_started` message or
the `Agent` result. For the sample agent in the tests, parallel calls are
`root/mcp__inventory__lookup:toolu_main_a` and `...:toolu_main_b`, and the leaf
subagent's call is
`root/Agent:toolu_agent/Agent:toolu_sub_agent/mcp__inventory__lookup:toolu_leaf_1`.
Claude Code 2.1.350 does not surface the messages of a subagent nested two deep
in the SDK stream. Its model and tool calls are still captured by the relay and
the hooks.

Errors and cancellation. A hook or relay capture failure is recorded in
`capture.errors` and raised as `Ineligible` when `instrument` exits normally.
Examples are a payload nested deeper than 64 levels, a Messages request that
`json.loads` rejects (an integer over 4300 digits, nesting past the recursion
limit, a body that is not a JSON object), and a stream line that is not UTF-8
or not JSON. It never changes the bytes of the agent's model call or the hook's
answer: the relay forwards the call whatever the capture does, and stops
observing a call once its capture fails. A model invocation opens together with
its `model.requested`, so a model invocation whose request could not be
recorded gets no events at all, and so does one that begins after `instrument`
has started to exit (its status is that exit's `cancelled` or `abandoned`). One
that fails after its request ends with `model.failed`, so `model.requested`
always comes first. An exception from the SDK propagates unchanged.
When the block exits by cancellation or by closing the generator, every open
invocation ends with `*.failed` and status `cancelled`. Otherwise an invocation
still open at exit ends `abandoned`. The relay then stops and shuts down every
upstream connection it holds, also one still waiting for response headers. A
connection that completes after that is closed before a request is sent. A
tool result with no `PostToolUse`, such as a denied call, ends its invocation
from the tool result message. The adapter
also raises `Ineligible` when an assistant message never passed through the
relay, which happens if settings override `ANTHROPIC_BASE_URL`.

Redaction and replay. The adapter keeps no tool or model payload after emitting
it. It retains identifiers, tool and model names and paths, a tool call's
argument digest, each MCP tool's schema digest, plus
`capture.session` and `capture.result`: unredacted copies of the session
metadata keys from the `init` message and the result summary (subtype, turns,
stop reason, duration, cost, usage), which hold no tool output or prompt.
Payloads are `replay_safe: false` unless the adapter can prove that a replay
substitutes the call (see [Replay eligibility](#replay-eligibility)): Claude
Code runs built-in tools itself and no hook can substitute them (see
[Substitution boundaries](#substitution-boundaries)). Chunk bodies and
error detail are always omitted by the capture SDK, so chunk and failure
events are never replay-safe. Content is omitted unless
the policy allows its pointer, and allowed content is scrubbed by the policy's
patterns, as `docs/sdk.md` describes. Either clears `replay_safe`.

### Replay eligibility

A capture seals replay-eligible only when every payload is `replay_safe`, and
the adapter marks one safe only inside the substitution boundary that
`anvil_server.mcp_fixtures` and `replay_sdk_options` implement: the model
endpoint and the MCP servers the agent's own options configure. The decision is
in `anvil_claude_agent_sdk.replay`:

| Event | `replay_safe: true` only when |
|---|---|
| any | the options set `tools=[]`, which offers the model no built-in tool. With any other `tools`, every payload is unsafe, even in a run that never called a built-in tool, because a replayed response could |
| `model.requested`, `model.completed` | every tool the request offers is `mcp__<server>__<tool>` of exactly one server named in `options.mcp_servers` (a mapping, plain names), with an `input_schema` object, and the request asks the provider to call no MCP server itself (`mcp_servers`) |
| `tool.requested` | the tool is such an MCP tool, the model was offered it under one schema only, and its arguments are a JSON object. The payload carries `arguments_schema_digest`, which is recorded for every call of such a tool whether or not built-in tools are off |
| `tool.completed` | its request was safe, the result is a non-empty list of MCP content blocks (served back unchanged), and the arguments equal the requested ones |
| `state.checkpoint` `claude-agent-sdk.session` | every tool in the `init` message is such an MCP tool |
| `message.created`, the result checkpoint | the first row holds |
| `model.chunk`, `*.failed`, a call ended from its tool result message (a denied call) | never |

`arguments_schema_digest` is `anvil_schema.canonical.tool_schema_digest`: the
lowercase hex SHA-256 of the RFC 8785 form of the tool's `inputSchema`. It is
the one definition: the fixture server's `schema_digest` is `sha256:` and this
value, and the server's canonical form (`anvil_server.canonical`) is the same
module. The adapter digests the `input_schema` Claude Code offered the model,
which Claude Code 2.1.350 passes through from the server's `inputSchema`
unchanged (including `$schema`, `additionalProperties` and defaults, checked
for an in-process and a stdio server). A replay against a server that declares
another schema refuses the call as `schema_changed`.

Every chunk event is unsafe, so a replay-eligible capture also needs
`ClaudeCapture(run, model_chunks=False)`, which records the assembled
`model.completed` response without `model.chunk` events, and a redaction
policy that allows every payload pointer the run uses (`/content`,
`/arguments`, `/result`, `/request`, `/response`, `/state`, `/label`). A
redaction anywhere makes the run ineligible, and so does a capture failure:
`instrument` then emits an unsafe `claude-agent-sdk.capture_failed`
checkpoint before it raises `Ineligible`. The server applies its own policy at
ingest and refuses to generate fixtures from an archive holding a value it
would redact. Subagents run through the built-in `Agent` tool, so a run with
subagents is never eligible.

Rejected configurations raise `Ineligible`: an unverified SDK or bundled CLI
version, any `cli_path` (even one naming the bundled binary), and Bedrock,
Vertex or Foundry routing (`CLAUDE_CODE_USE_BEDROCK` and the others), which
bypasses the relay. Other routes the 2.1.350 binary knows, such as
`CLAUDE_CODE_USE_GATEWAY`, are not rejected up front; their model responses
never pass the relay, so the run raises `Ineligible` when `instrument` exits.

Instrumentation can change behavior outside the tested setup:

- The relay connects upstream with the Python process's own `HTTPS_PROXY`,
  `NO_PROXY` and CA trust store, not with `options.env`. A host that reaches the
  API only through a proxy or CA given in `options.env` (`HTTPS_PROXY`,
  `NODE_EXTRA_CA_CERTS`) works without capture and gets a 502 from the relay
  with it.
- Rewriting `ANTHROPIC_BASE_URL` from `api.anthropic.com` to
  `http://127.0.0.1` moves Claude Code onto its code paths for a
  non-Anthropic host: the 2.1.350 binary, for example, does not send the API
  key for remote settings to such a host, and has gateway and bootstrap
  branches. The conformance tests use a `127.0.0.1` base URL in both the plain
  and the captured run, so they cannot see these differences. Against the
  production API they are untested.

The conformance tests (`tests/test_capture.py`, sample agent in
`tests/sample_agent.py`) run the pinned SDK against a scripted model on
`127.0.0.1` under the same isolation as the spike, and check:

- outcome: the same messages, result, tool calls, user hook calls and model
  conversation with and without capture;
- paths: distinct paths and invocations for parallel calls, which the sample
  tool forces to overlap, and for subagents nested two deep;
- redaction: a canary secret in tool output reaches the model but no event the
  exporter buffers or sends, with all content allowed and with the default
  policy;
- streaming: ordered chunks between request and completion, one per stream
  event, and assembled responses equal to the messages the SDK delivered;
- errors: a mid-stream model error that Claude Code retries, a raising tool in
  the nested subagent, an HTTP 400 that ends the run with the same SDK
  exception, and a call the user's own hook denies;
- cancellation: during a stalled model stream and during a tool call, with
  every invocation closed and the relay stopped;
- the relay alone: response bytes reach the client unchanged, credentials go
  upstream untouched, and a stream the capture cannot parse fails only the
  captured call;
- capture failures: a request nested 70 levels deep, a stream event nested
  80 deep, a stream line that is not UTF-8, a 2xx whole response that is not
  JSON or not a JSON object, and requests `json.loads` rejects (a 5000-digit
  integer, nesting past the recursion limit, a JSON array) pass
  through the real relay byte for byte, and the capture records each error and
  raises at exit, keeping request-first event order;
- request first at exit: a model request still being recorded when the block
  exits gets no events, rather than an ending with no request;
- relay hardening: a URL without the token is refused, a chunked request body
  is forwarded whole, a `begin` that raises (on a whole or a streamed
  response) or a stream observer that raises does not change the response and
  is reported, closing the
  relay aborts an upstream call still waiting for headers, and an upstream
  connection that completes after close is closed before a request is sent.

`tests/test_replay_eligibility.py` pins the replay decision: unit tests for
`anvil_claude_agent_sdk.replay`, and captured runs of the MCP-only sample
agent in `tests/capture_driver.py` (every payload safe with `tools=[]`, chunk
events unsafe, the digest equal to the server's declared schema's), of the
same agent with built-in tools available, of a run that calls the built-in
`Read`, and of a denied MCP call. `tests/test_claude_capture_replay.py` at the
repository root captures the sample agent with the pinned SDK, stores the
events through the server's `apply_policy`, seals and exports them, generates
a fixture server and replays the run through `replay_sdk_options` under the
isolation above, with the production server as a network canary; a run that
calls `Read` seals ineligible and the generator refuses it. Like
`tests/test_mcp_fixture_replay.py`, it needs `ANVIL_CLAUDE_AGENT_SDK_PYTHON`
and skips in CI.

## What is capturable

| Source | Model calls | Tool calls (built-in and MCP) | MCP protocol |
|---|---|---|---|
| Hooks: CLI `command` hooks from `--settings`, SDK `HookMatcher` callbacks | None. No hook event exists for a model call, and no payload carries `system`, `tools` or `messages` | `PreToolUse`: `tool_name`, `tool_input`, `tool_use_id`. `PostToolUse`: also `tool_response`. Failures go to `PostToolUseFailure` | Only as tool calls named `mcp__<server>__<tool>` |
| Session transcript `$CLAUDE_CONFIG_DIR/projects/<cwd key>/<session>.jsonl` | Final assistant messages (`id`, `model`, `usage`). Undocumented `api-request*` records, see below. No streaming chunks | `tool_use` and `tool_result` blocks, `toolUseResult` and the permission decision | No |
| SDK `SessionStore` (`session_store=`) | Final assistant messages and `prompt_snapshot` attachments (tool declarations, SDK prompt prefix). Not the `api-request*` records | Same as the transcript | No |
| SDK message stream | `AssistantMessage`, `ResultMessage` (usage, cost, `deferred_tool_use`). With `include_partial_messages`, raw stream events | `ToolUseBlock` and `ToolResultBlock` | No |
| Model endpoint (`ANTHROPIC_BASE_URL`) | The complete request (`model`, `system`, `tools`, `messages`, `thinking`, `max_tokens`, `metadata`, `context_management`) and the streamed response | Inside the requests | No |
| The MCP server or its transport | None | Calls to that server only | `initialize`, `tools/list`, `tools/call` and everything else |

Every hook payload carries `session_id`, `transcript_path` and `cwd`. The tests
check `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse` and `Stop`.
The SDK also declares `SubagentStart`, `SubagentStop`, `PreCompact`,
`Notification` and `PermissionRequest`. The spike does not exercise them.

Request records in the transcript: Claude Code 2.1.348 and 2.1.350 write
`api-request-shape` (the system prompt and tool declarations), `api-request-blob`
(content-addressed message tails) and `api-request` (params, plus a
`base`/`keep`/`tail` chain, `cacheControl` paths and a `requestDigest`). The
tests pin that one `api-request` record exists per model request, with the
matching model and tool names. These records are undocumented and unversioned.
Assistant turns in a `tail` are referenced by a hash that matches no stored blob
and no obvious serialization. The spike did not rebuild a byte-exact request from
them. Treat them as evidence, not as a capture contract. The SDK `SessionStore`
mirror drops them, so only the local file holds them. The request `metadata`
field carries a user identifier, which capture must redact.

## Substitution boundaries

Substitution is possible at exactly two places. The tests prove both with the
canary.

- **Model endpoint.** Set `ANTHROPIC_BASE_URL` to a scripted or replay server that
  speaks the Messages API, including SSE. All model calls in the tested runs went
  there. Side queries (title generation and others) did not appear in `-p` runs.
  A replay endpoint must still answer any it receives.
- **MCP server.** Replace the server's configuration under the same server name,
  so tool names stay `mcp__<server>__<tool>`. For the CLI, use `--mcp-config` with
  `--strict-mcp-config`, which ignores every other MCP configuration. For the SDK,
  pass `mcp_servers=` with an in-process `create_sdk_mcp_server` fixture or a
  fixture stdio server, and `setting_sources=[]`. The production server is never
  started. The tests pin this with the production server configured under the
  same name in user scope (`$CLAUDE_CONFIG_DIR/.claude.json`) and in a project
  `.mcp.json` approved by `enableAllProjectMcpServers`. A control run without
  the substitution starts that production server. This must happen in
  configuration. Claude Code spawns stdio MCP servers at session start, before
  any hook runs or any tool is called, so a hook cannot stop a production server
  from starting.
  `anvil_server.mcp_fixtures` generates such a fixture server from a sealed,
  replay-eligible recording, and `replay_sdk_options` / `replay_cli_arguments`
  return the substituted servers with both exclusions set (see "MCP fixture
  server" in [recorded-reexecution.md](recorded-reexecution.md)).

Substitution is **not** possible for built-in tools (`Bash`, `Write`, `Edit` and
the rest). No hook can skip a built-in tool's execution and hand the model a
recorded result. The tests prove each of these on 2.1.348 and 2.1.350:

| Hook output | Canary | What the model sees |
|---|---|---|
| `PreToolUse` `permissionDecision: "deny"` | Not run | `tool_result` with `is_error: true`, `"PreToolUse:Bash hook error: <reason>"`. This blocks the call and does not substitute it |
| `PreToolUse` `updatedInput` | Not run, but the rewritten command still runs on the host | Output of the rewritten command |
| `PostToolUse` `updatedToolOutput` | **Runs** before the hook fires | The replacement |
| `PreToolUse` `continue: false` (CLI 2.1.348 only) | **Runs.** The run then ends with `terminal_reason: "hook_stopped"` | Nothing. The model is not called again |
| `PreToolUse` `permissionDecision: "defer"` | Not run. The run ends with `terminal_reason: "tool_deferred"` and `deferred_tool_use` | Nothing. **Resuming the session runs the deferred call** |

MCP tools take the same hook outputs (`updatedMCPToolOutput` also runs after the
tool). Substitute the server instead of using hooks. The spike tests the
PostToolUse and defer behavior with `Bash` only. It does not repeat them for MCP
tools.

## Supported matrix and uncovered gaps

| Surface | Evidence / limitation |
|---|---|
| Model endpoint substitution (CLI and SDK) | Scripted SSE endpoint on 127.0.0.1. Every test runs against it |
| MCP server substitution, CLI stdio fixture | `--strict-mcp-config` fixture. Canary absent, production server never spawned, also when configured in user scope and project `.mcp.json` |
| MCP server substitution, SDK in-process fixture | `create_sdk_mcp_server`. Canary absent, production server never spawned, also when configured in user scope and project `.mcp.json` |
| Tool call capture from hooks | `PreToolUse`/`PostToolUse` name, input, `tool_use_id`, response (CLI and SDK) |
| Transcript and `SessionStore` capture | `tool_use`/`tool_result` present. `api-request*` records in the file only |
| Built-in tool blocking | `deny` prevents execution and returns an error (CLI and SDK) |
| Built-in tool substitution | **Impossible.** `PostToolUse` replacement runs the tool first (CLI and SDK). A deferred call runs on resume. `updatedInput` still runs a command. `continue: false` still runs the tool (CLI) |
| Model call capture from hooks | **None.** No model hook exists. Only the endpoint sees complete requests |
| Exact model request from the transcript | Undocumented `api-request*` records. Not reconstructed. The format may change in any release |
| Streaming chunks | Not in hooks or transcripts. The adapter's model relay sees every stream event. SDK `include_partial_messages` is not used or tested |
| MCP protocol traffic (`initialize`, `tools/list`, resources, prompts, notifications) | Not visible in hooks or transcripts. Server start-up and discovery run before any hook |
| MCP servers under a different server name | Excluded only by `--strict-mcp-config` or `setting_sources=[]`, not by substitution. `tests/test_mcp_fixture_replay.py` configures user-scope and project `.mcp.json` servers under the same name, another name and a case-different name, runs the SDK with `replay_sdk_options` and the CLI with `replay_cli_arguments` (both options each) and fails on any contact. A control run with neither option contacts the other-name and case-different servers. Project scope hides a user-scope server of the same name |
| MCP tools added by plugins or settings files | Untested. Settings files, and plugins they enable, are setting sources, excluded by `setting_sources=[]` or `--strict-mcp-config`. A plugin passed in the options is not: the SDK adds `--plugin-dir` for each `plugins=` entry whatever `setting_sources` is, so only `--strict-mcp-config` excludes its MCP servers. `replay_sdk_options` and `replay_cli_arguments` set both and pass no plugin, and a replay must add none (see [recorded-reexecution.md](recorded-reexecution.md#mcp-fixture-server)) |
| System-wide managed settings (`/etc/claude-code`, referenced by the 2.1.348 binary) | Untested. A fresh `HOME` and `CLAUDE_CONFIG_DIR` do not isolate them, so administrator hooks, permissions or MCP servers on the host would load into spike or replay runs. Whether managed MCP configuration overrides `--strict-mcp-config` is untested. Check before relying on MCP substitution on a managed host |
| `CLAUDE.md` files in parent directories of `cwd` | Untested. Not isolated by `HOME` or `CLAUDE_CONFIG_DIR`. Claude Code may read them into the system prompt, which changes the recorded requests |
| Subagents (`Agent` tool) | Foreground subagents nested two deep are captured (see [Capture adapter](#capture-adapter)). Background subagents are untested. Built-in tools inside them have the same execution gap |
| Skills, slash commands, background tasks, `Monitor` | Untested |
| Server-side tools (`WebSearch`) and client fetches (`WebFetch`) | Untested. `WebFetch` would reach the network from the host |
| Non-essential traffic (telemetry, feature flags, update checks) | Reaches `api.anthropic.com` unless `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` is set |
| Environment inheritance through the SDK | `os.environ` is merged into the CLI. The caller must scrub credentials |
| Hook failure and timeout semantics, `PreCompact`, compaction | Untested. The SDK documents that a failing callback counts as no decision unless `HookMatcher.on_failure="block"` |
| Session resume, fork and file checkpointing | Only the defer-then-resume path is tested |
| Other SDK or CLI versions | Skipped. The pins above are the only verified matrix |

Hooks are observation and blocking points, not a replay boundary. A replay of a
Claude Code agent must substitute the model endpoint and every MCP server, and it
must run with built-in tools that have side effects disabled (`tools`,
`disallowed_tools`) or inside the separately enforced isolated runner. A hook
cannot make a built-in tool safe to replay.
