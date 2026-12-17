# `claude plugin eval` regression cases from recordings

`anvil export claude-eval` turns a sealed recording of a Claude Code session
into a regression case for `claude plugin eval`, Claude Code's own eval runner.
The case replays the recorded prompt in a sandboxed Claude Code and checks that
the agent still makes the recorded tool calls. It needs no provider secret to
grade and never reaches a production tool:

- every MCP tool the session called is answered by a fixed mock holding the
  recorded result, guarded by the recorded arguments;
- the files the session's `Write` and `Edit` calls touched are restored to
  their recorded state before the session by a generated scaffold script, so
  built-in tools run against that scaffold only;
- every grader is deterministic (`tool_used`, `tool_order`, `file_exists`,
  `regex`); there is no `llm` or `baseline` grader.

The module is `anvil_server.claude_eval` (export version `1`). The case format
was verified against Claude Code **2.1.351** (`SUPPORTED_CLAUDE_CODE`). It is
not a versioned contract of Claude Code, so another version may read it
differently; the end-to-end test skips on any other version.

## Export a recording

```sh
anvil export claude-eval run.anvil --out my-plugin/evals-run-0347 \
  --tools inventory=inventory-tools.json
```

| Argument | Meaning |
|---|---|
| `RUN` | The run's recording archive, as `GET /v1/projects/{project_id}/recordings/{recording_id}/archive` returns it |
| `--out DIR` | Eval directory to write. It must be missing or empty; nothing is overwritten |
| `--tools SERVER=FILE` | Optional, once per MCP server: the server's saved `tools/list` response (`{"tools": [...]}`). The mock then shows the agent the real tool description and schema; without it Claude Code serves a permissive schema and warns |
| `--case-name NAME` | Case directory name, default `recorded-session` |

The archive is verified exactly as `POST /imports:verified` verifies one, and
must be `sealed_complete` with a schema version 2 manifest (attested payloads).
The command prints a JSON summary with the files written and the
`claude plugin eval` command line to run them with.

| `anvil export` exit | Meaning |
|---|---|
| 0 | The case was written |
| 1 | Usage error: unreadable archive or `--tools` file, or `--out` is not empty |
| 2 | The recording cannot become a case; the error names a code from the table below. Nothing is written |

Output, for one recording (export one recording per eval directory, because
mocks are shared by every case in a directory):

| File | Holds |
|---|---|
| `<case>/case.yaml` | `schema_version: "1.0"`, the recorded prompt, `runs: 1`, `allowed_tools` (the recorded tools), the graders |
| `<case>/scaffold.sh` | Present when an edited file existed before the session. Writes those files (recorded bytes and mode) as relative paths in the case's working directory, with `printf` and octal escapes. It runs nothing else |
| `<case>/anvil-export.json` | Export version, Claude Code version, run ID, the recording's manifest SHA-256, the tools to grant and whether the case has a scaffold. No timestamp |
| `mocks/<server>/<tool>.md` | A fixed mock: `type: fixed`, an `expect:` guard with the recorded arguments, and the recorded result as its body |
| `mocks/<server>/_tools.json` | With `--tools`: the declarations, canonical JSON |

The same archive always produces the same bytes: the files depend only on the
recording's content and the export version. Golden files pin this
(`server/tests/claude_eval/golden`).

## Run the case

Put the eval directory below the plugin under test (or any directory, to run
against Claude Code without a plugin) and run, from CI:

```sh
claude plugin eval ./my-plugin --eval-dir evals-run-0347 --trust-plugin --no-publish \
  --mocks record --ablation none --scaffold \
  --allow-tools Edit Write mcp__inventory__lookup --json result.json
```

- `--mocks record` (the default) serves `mocks/`. A server with no mock is not
  started. Never add `--allow-real-servers`: it starts real servers that have
  no mock.
- `--scaffold` runs `scaffold.sh`. Claude Code runs no scaffold without it and
  the case then runs against an empty working directory, so a recorded `Edit`
  fails and the case fails.
- `--allow-tools` grants the gated tools the case needs; `anvil-export.json`
  lists them. `Write` and `Edit` stay confined to the case's working
  directory: a write outside it is denied (the end-to-end test checks this).
  `Bash` is never granted, and a recording that used it is refused.
- `--no-publish` keeps the report local; `--trust-plugin` answers the
  first-run trust prompt, which CI cannot.
- No grader calls a model, so grading needs no key. The agent itself still
  calls the model `claude` is configured with; the tests point
  `ANTHROPIC_BASE_URL` at a scripted model on 127.0.0.1 with a dummy key.

### Exit codes

Observed with Claude Code 2.1.351:

| `claude plugin eval` exit | Meaning |
|---|---|
| 0 | Every case scored at or above `--threshold` (default 1.0: every grader passed) |
| 1 | A case scored below the threshold, or the suite could not run: a case or mock file failed to load, a run could not start, an option was invalid, or the directory was not trusted. With `--json`, a run's `error` and `aborted` fields tell the two apart |
| 2 | `--max-cost-usd` was reached and the run aborted with partial results (from `claude plugin eval --help`; the tests do not set a ceiling) |

A call that violates a mock's `expect:` guard aborts the run (`aborted` names
the server, tool and argument) and scores 0, so the case exits 1.

## What the case checks

For each distinct recorded call, a `tool_used` grader requires exactly the
recorded number of calls whose input holds every recorded top-level argument
with its recorded value (`input_match`, one lookahead per argument, so key
order does not matter). For built-in tools `file_path` is matched by its path
inside the working directory, because the case runs in a fresh directory. Then:

- `count-<tool>`: the tool's total number of calls;
- `no-unrecorded-arguments-<tool>` (MCP tools): no argument key, at any depth,
  that the recording never used;
- `order-<n>`: the tools' first calls in recorded order (`tool_order`);
- `file-<path>`: each file the session created exists (`file_exists` only sees
  files the run created, so restored files are checked through the recorded
  `Edit` and `Write` arguments instead);
- `no-unrecorded-tools`: the trace holds no call to any other tool
  (`ToolSearch`, which loads deferred MCP tool definitions, is allowed);
- `no-tool-errors`: no tool result in the trace is an error. A recording with
  a failed call is refused, so any error is a regression.

The mock's `expect:` guard checks every recorded scalar argument at its path
(arrays by index) before the recorded result is served.

## Refusals

A recording the case format cannot reproduce faithfully is refused, never
exported with a weaker check:

| Code | Why |
|---|---|
| `RECORDING_INVALID`, `RECORDING_POLICY_REFUSED` | The archive fails verification, or holds a value the server's redaction policy would change |
| `RECORDING_NOT_ATTESTED`, `RECORDING_INCOMPLETE` | Manifest schema version 1, or not `sealed_complete` |
| `RECORDING_REDACTED` | A recorded value was redacted, so it is not what the session saw |
| `RECORDING_NOT_EXPORTABLE` | More than one stream, or a call without its request, result or arguments |
| `PROMPT_UNSUPPORTED` | Not exactly one text user prompt |
| `UNSUPPORTED_TOOL` | A built-in tool other than `Read`, `Edit` and `Write` (for example `Bash`, `Glob`, `WebFetch`), or an MCP tool name that cannot name a mock (`__` inside the server or tool name) |
| `TOOL_FAILED` | A recorded call failed |
| `RESTORE_INCOMPLETE` | An edit's restore data is missing, incomplete, redacted, omitted or does not match its digest; a `Read` of a file the recording does not hold; or changes no recorded edit explains (`unattributed_changes`) |
| `RESTORE_UNSAFE_PATH` | A file path outside the working directory or with characters the scaffold does not write |
| `MCP_CALLS_DIVERGE` | One MCP tool called with different arguments or results: a fixed mock has one answer |
| `MCP_RESULT_UNSUPPORTED` | A result that is not exactly one non-error text block, or text with surrounding whitespace or `\r` (Claude Code trims a mock's body) |
| `TOOL_UNDECLARED`, `TOOL_SCHEMA_MISMATCH`, `SERVER_NOT_RECORDED` | `--tools` does not declare a recorded tool, declares a schema other than the recorded digest, or names a server the session never called |

## Limits

These come from the case format of Claude Code 2.1.351:

- A fixed mock answers every call of its tool with one result, so a session
  that called one MCP tool with different arguments is refused. Claude Code's
  agent mocks can vary, but they answer with a model, and their saved replays
  are keyed by a hash Claude Code does not document.
- `expect:` compares values as text and checks only the paths it lists: `1`
  and `"1"` both match, and extra array elements pass it. The graders catch
  extra keys; a number recorded as `1` and sent as `"1"`, a float, a `null`
  inside a nested value and a longer array are not caught. A top-level `null`
  or string, boolean or integer is matched exactly by `input_match`.
- Only one-prompt sessions are exported. Claude Code's `context.history_file`
  resumes a saved session transcript, but that transcript is Claude Code's
  internal format, which Anvil does not record.
- File contents after the session are not compared directly; the graders
  check the recorded `Edit` and `Write` arguments against a restored start.
  Files no edit tool touched (for example `README.md` in the test recording)
  were never recorded, so the scaffold does not create them.
- The final assistant text is not graded: wording is not tool behaviour.
- The recorder plugin supports Claude Code 2.1.348; the case format was
  verified on 2.1.351. `claude plugin eval` was not checked on 2.1.348.

## Tests

```sh
PYTHONPATH=server:sdk/python .venv/bin/python -m pytest -q server/tests/test_claude_eval.py
unshare -n -r sh -c 'ip link set lo up; PYTHONPATH= .venv/bin/python -m pytest -q adapters/claude-code/tests/test_claude_eval_e2e.py'
```

`server/tests/test_claude_eval.py` compares the export of the pinned recording
`server/tests/claude_eval/recording.anvil` with the golden files, runs the
scaffold and checks it restores exactly the recorded files (including bytes a
shell would interpret), and re-seals edited copies of the recording to check
every refusal. The pinned recording was written by
`adapters/claude-code/tests/claude_eval_session.py` with the recorder's own
hooks and uploader.

`adapters/claude-code/tests/test_claude_eval_e2e.py` records the same session,
exports it and runs `claude plugin eval` 2.1.351 against a scripted model on
127.0.0.1, under the same isolation as the recorder's CLI tests: no inherited
environment, fresh `HOME` and `CLAUDE_CONFIG_DIR`, a dummy key,
`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`, and a refusing proxy whose every
attempt fails the test. The recorded calls pass with exit 0 and the recorded
result served by the mock. Each regression exits 1: without `--scaffold` the
recorded `Edit` fails; a different `Edit` and a `Write` outside the working
directory (which is denied and writes nothing); an MCP call with other
arguments (aborted by `expect:`); and a call to an MCP tool the recording never
called. It skips when `claude` is missing or not 2.1.351. `scripts/verify.sh`
does not collect `adapters/`.
