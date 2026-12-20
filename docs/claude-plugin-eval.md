# `claude plugin eval` regression cases from recordings

`anvil export claude-eval` turns a sealed recording of a Claude Code session
into a regression case for `claude plugin eval`, Claude Code's own eval runner.
The case replays the recorded prompt in a sandboxed Claude Code and checks that
the agent still makes the recorded tool calls. It needs no provider secret to
grade and never reaches a production tool:

- every MCP tool the session called is answered by a fixed mock holding the
  recorded result;
- every recorded call is graded by its exact input (key order aside), and
  every file path exactly inside the case's working directory;
- the files the session's `Write` and `Edit` calls touched are restored to
  their recorded state before the session by a generated scaffold script, so
  built-in tools run against that scaffold only;
- every grader is deterministic (`tool_used`, `tool_order`, `file_exists`,
  `regex`); there is no `llm` or `baseline` grader.

The module is `anvil_server.claude_eval` (export version `1`). The case format
was verified against Claude Code **2.1.351** (`SUPPORTED_CLAUDE_CODE`). It is
not a versioned contract of Claude Code, so another version may read it
differently; the end-to-end test skips on any other version.

Recorded sessions committed to this repository, such as the failed sessions
whose generated cases the test-power benchmark (#348) measures, go through
review and approval first: see [Add a recorded session to a corpus](claude-code-plugin.md#add-a-recorded-session-to-a-corpus).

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
| `--case-name NAME` | Case directory name, default `recorded-session`: lowercase letters, digits and hyphens, at most 63 characters, not `results` or `mocks` (Claude Code runs no case there) |

The archive is verified exactly as `POST /imports:verified` verifies one, and
must be `sealed_complete` with a schema version 2 manifest (attested payloads).
The command prints a JSON summary with the files written and the
`claude plugin eval` command line to run them with.

| `anvil export` exit | Meaning |
|---|---|
| 0 | The case was written |
| 1 | Usage error: an unreadable archive or `--tools` file, `--out` is not empty, or an option the export refuses (`INVALID_CASE_NAME`, `INVALID_TOOLS`, `TOOL_UNDECLARED`, `TOOL_SCHEMA_MISMATCH`, `SERVER_NOT_RECORDED`). Nothing is written |
| 2 | The recording cannot become a case; the error names a code from the table below. Nothing is written |

Output, for one recording (export one recording per eval directory, because
mocks are shared by every case in a directory):

| File | Holds |
|---|---|
| `<case>/case.yaml` | `schema_version: "1.0"`, the recorded prompt, `runs: 1`, `allowed_tools` (the recorded tools), the graders |
| `<case>/scaffold.sh` | Present when an edited file existed before the session. Writes those files (recorded bytes and mode) as relative paths in the case's working directory, with `printf` and octal escapes. It runs nothing else |
| `<case>/anvil-export.json` | Export version, Claude Code version, run ID, the recording's manifest SHA-256, the tools to grant and whether the case has a scaffold. No timestamp |
| `mocks/<server>/<tool>.md` | A fixed mock: `type: fixed`, an `expect:` guard with the recorded arguments it can state, and the recorded result as its body |
| `mocks/<server>/_tools.json` | With `--tools`: the declarations, canonical JSON |

The same archive always produces the same bytes: the files depend only on the
recording's content and the export version. Golden files pin this
(`server/tests/claude_eval/golden`).

### How the YAML is written

Claude Code reads `case.yaml` and mock front matter as YAML 1.2, and ends front
matter at the next `---` anywhere in it, even inside a quoted string. A YAML 1.1
writer such as PyYAML leaves strings like `1e3` or `0o17` unquoted, which YAML 1.2
reads as numbers, and breaks strings at characters such as U+2028. So the
export writes its YAML itself:

- every string is quoted: single-quoted when it is printable ASCII, otherwise
  double-quoted printable ASCII with escapes (`\n`, `\x85`, `\u2028`,
  `\ufeff`, `\U0001f600`, ...), so no string is read as a number, boolean or
  null, and no recorded character becomes a line break or document marker;
- integers, `true`, `false` and `null` are written as JSON writes them;
- a key is plain only when it is lowercase letters, digits and `_` and not a
  YAML 1.1 boolean or null word; any other key is quoted;
- in mock front matter every `-` inside a string is written `\x2d`, so
  front matter holds no `---`. A mock body may hold `---` lines: front matter
  ends at the first one.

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

Claude Code grades `input_match` against `JSON.stringify` of the call's input,
and a `trace` regex against the run's trace (one JSON line per event, the first
being the init event that names the working directory).

- `call-<n>-<tool>` (`tool_used`): for each distinct recorded call, exactly the
  recorded number of calls whose input is exactly the recorded input, at every
  depth, with object keys in any order: the same keys, no others, and each
  value with its recorded JSON type and text (strings, integers, floats as
  JavaScript prints them, booleans, `null`, arrays of the recorded length).
  Two exceptions, both for built-in tools: `file_path` is matched by its path
  inside the working directory, because the case runs in a fresh directory
  whose name is not known in advance; and an `Edit` recorded without
  `replace_all` also matches `"replace_all":false`, the default Claude Code
  adds before the call is graded;
- `count-<tool>`: the tool's total number of calls;
- `order-<n>`: the tools' first calls in recorded order (`tool_order`);
- `recorded-calls` (`regex` on the trace): every recorded call, in recorded
  order, with its exact input as above, and a built-in call's `file_path`
  exactly the working directory named by the trace's init event followed by
  the recorded relative path (`{cwd}/sub/notes.txt` or `{cwd}/./notes.txt` do
  not match `{cwd}/notes.txt`);
- `file-<path>`: each file the session created exists (`file_exists` only sees
  files the run created, so restored files are checked through the recorded
  `Edit` and `Write` arguments instead);
- `no-unrecorded-tools`: the trace holds no call to any other tool
  (`ToolSearch`, which loads deferred MCP tool definitions, is allowed);
- `no-tool-errors`: no tool result in the trace is an error. A recording with
  a failed call is refused, so any error is a regression.

The mock's `expect:` guard aborts the run at a call whose recorded string,
boolean or integer arguments differ, before the recorded result is served. It
compares values as text, addresses nested values by dotted paths and cannot
state `null` or floats, so it lists only the values it can address (keys of
letters, digits, `_` and `-`). It is an early abort, not the check: the
graders above check every value exactly, including those the guard leaves
out, so a call with other arguments fails the case either way.

Together, the count graders, `no-unrecorded-tools`, `recorded-calls` and
`no-tool-errors` require that the run made exactly the recorded calls, in the
recorded order, with the recorded inputs and paths, each succeeding, starting
from the files the scaffold restored. `Read`, `Edit` and `Write` are
deterministic, so the edited files end with the recorded contents.

## Refusals

A recording the case format cannot reproduce faithfully is refused, never
exported with a weaker check:

| Code | Why |
|---|---|
| `RECORDING_INVALID`, `RECORDING_POLICY_REFUSED` | The archive fails verification, or holds a value the server's redaction policy would change |
| `RECORDING_NOT_ATTESTED`, `RECORDING_INCOMPLETE` | Manifest schema version 1, or not `sealed_complete` |
| `RECORDING_REDACTED` | A recorded value was redacted, so it is not what the session saw |
| `RECORDING_NOT_EXPORTABLE` | More than one stream, or a call without its request, result or arguments |
| `ARGUMENT_UNSUPPORTED` | A recorded argument holds an integer beyond 2^53 - 1 (a JavaScript number cannot hold it, so the call's input would not be the recorded value) or a value with no exact JSON form (a non-finite number, an unpaired surrogate) |
| `PROMPT_UNSUPPORTED` | Not exactly one text user prompt |
| `UNSUPPORTED_TOOL` | A built-in tool other than `Read`, `Edit` and `Write` (for example `Bash`, `Glob`, `WebFetch`), or an MCP tool name that cannot name a mock (`__` inside the server or tool name) |
| `TOOL_FAILED` | A recorded call failed |
| `RESTORE_INCOMPLETE` | An edit's restore data is missing, incomplete, redacted, omitted or does not match its digest; a `Read` of a file the recording does not hold; or changes no recorded edit explains (`unattributed_changes`) |
| `RESTORE_UNSAFE_PATH` | A file path outside the working directory or with characters the scaffold does not write |
| `AMBIGUOUS_PATHS` | One recorded file path ends with another (`notes.txt` and `sub/notes.txt`): `call-<n>` graders match a path by its end, so they could not tell the calls apart |
| `MCP_CALLS_DIVERGE` | One MCP tool called with different arguments or results: a fixed mock has one answer |
| `MCP_RESULT_UNSUPPORTED` | A result that is not exactly one non-error text block; text with surrounding whitespace (as Python or JavaScript trims, so including a byte order mark) or `\r` (Claude Code trims a mock's body); or text holding `{{` (Claude Code templates a mock's body, see Limits) |

These refuse the operator's options, not the recording, and exit 1:

| Code | Why |
|---|---|
| `INVALID_CASE_NAME` | `--case-name` is not lowercase letters, digits and hyphens (at most 63, starting with a letter or digit), or is `results` or `mocks`, which Claude Code reserves |
| `INVALID_TOOLS` | A `--tools` file is not a valid list of MCP tool declarations |
| `TOOL_UNDECLARED`, `TOOL_SCHEMA_MISMATCH`, `SERVER_NOT_RECORDED` | `--tools` does not declare a recorded tool, declares a schema other than the recorded digest, or names a server the session never called |

## Limits

These come from the case format of Claude Code 2.1.351:

- A fixed mock answers every call of its tool with one result, so a session
  that called one MCP tool with different arguments is refused. Claude Code's
  agent mocks can vary, but they answer with a model, and their saved replays
  are keyed by a hash Claude Code does not document.
- `expect:` compares values as text and checks only the paths it lists, so
  it is an early abort only; the graders check every value exactly (see
  above).
- A built-in call's `file_path` is matched exactly only by `recorded-calls`,
  whose trace regex knows the working directory; the per-call `call-<n>`
  graders match it by its end. `AMBIGUOUS_PATHS` refuses recordings where that
  could mix up two paths.
- Only one-prompt sessions are exported. Claude Code's `context.history_file`
  resumes a saved session transcript, but that transcript is Claude Code's
  internal format, which Anvil does not record.
- No grader of Claude Code 2.1.351 reads file contents: `file_exists` only
  checks that a file the run created exists, and the `regex` grader's `files`
  target is the list of names of files the run created, not their contents.
  So final contents are not compared directly. They are fixed instead by the
  restored start and the exact calls in exact order (see above). Files no
  edit tool touched (for example `README.md` in the test recording) were
  never recorded, so the scaffold does not create them.
- Claude Code templates a fixed mock's body and has no escape for it. It
  replaces `{{ input.<path> }}` (letters, digits, `_`, `.` and `-` after
  `input.`, with any JavaScript whitespace or none inside the braces) with the
  call's input at that dotted path: a string as it is, an object or array as
  JSON, and a missing path as empty text. It reads `{{ file:<name> }}` as a
  fixture to include, and fails the call when there is none. A backslash does
  not escape either form, and more braces around one are kept around the
  substitution (`{{{input.sku}}}` becomes `{A}`). Other text in double braces,
  single braces, `$` patterns and `$ARGUMENTS` are served as they are, and
  argument values and the prompt are not templated. As a recorded result
  holding such text would be served altered, any result holding `{{` is
  refused with `MCP_RESULT_UNSUPPORTED`, which also covers a form a later
  version might add.
- Claude Code passes hooks a built-in tool's `file_path` made absolute (a
  model's `notes.txt` or `./notes.txt` reaches `PreToolUse` as
  `<cwd>/notes.txt`), while the trace graders read keeps the path the model
  sent. The recorder stores the hook's input, so a recording does not hold
  whether the model sent a relative path. The case expects the absolute path
  in the case's working directory: when the model sends a relative path, even
  the one it sent in the recorded session, `recorded-calls` fails and the
  command exits 1. `call-<n>` matches the path only by its `/<relative path>`
  suffix, so it still passes for `./notes.txt` and fails only for a path with
  no directory part, such as `notes.txt`. This fails closed. Claude Code's tool
  descriptions ask for absolute paths.
- The final assistant text is not graded: wording is not tool behaviour.
- The recorder plugin is verified on Claude Code 2.1.348 to 2.1.351 and
  records a newer version sealed incomplete; the case format was verified on
  2.1.351. `claude plugin eval` was not checked on 2.1.348.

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
arguments (aborted by `expect:`); a call to an MCP tool the recording never
called; an `Edit` with an added `replace_all: true`; and the recorded `Write`
one directory down inside the working directory. A second recording's MCP call
holds strings YAML 1.1 and 1.2 read differently (`1e3`, `0o17`, `1234e56`,
U+2028, U+2029, U+0085, a byte order mark, a `---` line), keys `expect:`
cannot address, a nested `null`, an array and a float, and returns a body with
a `---` line: it passes as recorded, with the recorded body served, and fails
when the nested value, float, `null` or array length changes. A mock body
holding `{{ input.<path> }}` forms is served templated from the call's input,
so a recording whose result holds them is refused with `MCP_RESULT_UNSUPPORTED`,
while a body with single braces, `}}`, `$` patterns and `$ARGUMENTS` is
exported and served byte for byte.
It skips when `claude` is missing or not 2.1.351. `scripts/verify.sh`
does not collect `adapters/`.
