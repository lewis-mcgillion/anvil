# Claude Code session recorder plugin

`adapters/claude-code` holds `anvil-recorder`, a Claude Code plugin that records
a Claude Code session into Anvil as one run: the conversation, every tool call
with its input and output, and the file changes a replay needs to restore the
working tree, uploaded to an Anvil server or sealed to a folder on disk
([local mode](#local-mode-seal-sessions-to-a-folder)). The tests cover the built-in `Write`, `Edit` and `Bash` tools;
MCP tools pass through the same hooks but are untested. The run is sealed when the session ends.

It builds on the interception spike in [claude-agent-sdk.md](claude-agent-sdk.md):
hooks see every tool call, the session transcript holds the conversation, and
no hook sees a model request.

| Component | Version |
|---|---|
| Plugin `anvil-recorder` (`anvil-claude-code`) | `0.1.0`, Apache-2.0 |
| Claude Code CLI | Verified: `2.1.348`, `2.1.349`, `2.1.350`, `2.1.351` (`anvil_claude_code.VERIFIED_CLAUDE_CODE`). Newer versions are recorded with a gap, older ones are not uploaded |
| Anvil capture SDK (`anvil-schema`) | `1.1.0` or newer, needed by the uploader (local mode imports `anvil_schema.recording`, new in 1.1.0) |
| Python for the hooks | 3.10 or newer, Linux or macOS (the buffer lock uses `fcntl`) |

## Claude Code versions

Hook payloads and transcripts are not a versioned contract, so the recorder
keeps a list of the versions it was checked against,
`anvil_claude_code.VERIFIED_CLAUDE_CODE`, oldest first. The uploader takes
the version from the session transcript (the first entry with a `version`) and
treats the session by `anvil_claude_code.version_support`:

| Version | Outcome |
|---|---|
| On the verified list | Recorded and uploaded as described below |
| A plain `major.minor.patch` newer than `2.1.348` (`MINIMUM_CLAUDE_CODE`) but not on the list, including one between two verified versions | Recorded and uploaded the same way, with one more `capture.gap` (the unverified-version gap, below). The run is sealed incomplete |
| Older than `2.1.348` | Not uploaded. A local capture gap says `unsupported Claude Code version` |
| Missing, not a string, or not a plain `major.minor.patch` of ASCII digits without leading zeros and at most nine digits a part (`v2.1.351`, `2.1.351-beta.1`, `2.1`, ` 2.1.351`, `2.1.1000000000`) | Not uploaded, with the same local gap |

A pre-release or build version is not a plain `major.minor.patch`, so it is
`unsupported` whatever it is a pre-release of: `2.1.351-beta.1` of a verified
version and `2.2.0-beta.1` of a newer one alike are not uploaded.
`version_support` never raises: any value it cannot classify is `unsupported`.

The unverified-version gap is the run's first event after `run.started`:

```json
{"reason": "unknown", "after_sequence": 0, "replay_safe": false,
 "detail": "Claude Code 2.1.352 is not a verified version: its hook and transcript formats are unverified"}
```

Nothing else about the run changes, and `run.started` still names the version
in `input.claude_code_version`. The plan assumes hook payloads and transcript
entries shaped as the verified versions write them. For an unverified version
nobody checked that, so its events may be missing or wrong in ways the
uploader cannot detect; the gap says so, and the run cannot be sealed
complete. A session is never dropped because its version is new. The local gap for an old or malformed version
holds no part of the version string.

### Adding a version

1. Install the version somewhere other than your own Claude Code, for example
   `npm i --prefix /tmp/cc-2.1.352 @anthropic-ai/claude-code@2.1.352`.
2. Add it to the end of `VERIFIED_CLAUDE_CODE` in
   `adapters/claude-code/plugin/src/anvil_claude_code/__init__.py`.
3. Run the end-to-end tests against it, with the isolation below, for example
   `ANVIL_CLAUDE_CLIS=/tmp/cc-2.1.352/node_modules/.bin/claude python -m pytest adapters/claude-code/tests/test_plugin.py`,
   inside a loopback-only network namespace. Every test for the version must
   pass, not skip.
4. Update the version table above and the recorded verification below.

If any test fails, leave the version off the list: its sessions are still
recorded, with the unverified-version gap, until the recorder handles the
change and the version passes.

## Install from the local marketplace

`adapters/claude-code` is a marketplace (`.claude-plugin/marketplace.json`,
named `anvil`) with one plugin in `plugin/`:

```sh
claude plugin marketplace add ./adapters/claude-code
claude plugin install anvil-recorder@anvil
```

Configure it in the environment Claude Code starts with. Without all three
Anvil server variables, or `ANVIL_RECORDER_DIR`, every hook returns at once
and nothing is written:

| Variable | Meaning |
|---|---|
| `ANVIL_URL` | Capture API base ending in `/v1`. HTTPS, or HTTP on loopback only |
| `ANVIL_API_KEY` | A `capture:write` key |
| `ANVIL_PROJECT_ID` | The project's UUIDv7. In local mode alone, the project the run is sealed under (see [local mode](#local-mode-seal-sessions-to-a-folder)) |
| `ANVIL_RECORDER_DIR` | An absolute path: seal each session to this folder (see [local mode](#local-mode-seal-sessions-to-a-folder)) |
| `ANVIL_RECORDER_PYTHON` | Interpreter for the hooks, default `python3`. It must import `anvil` (`pip install ./sdk/python`) |

Claude Code passes its environment to every tool, so a `Bash` call can print
`ANVIL_API_KEY`. The uploader adds the key itself to the redaction patterns.

## Local mode: seal sessions to a folder

With `ANVIL_RECORDER_DIR` set and the three server variables not all set, the
recorder needs no Anvil server. The uploader seals each session as one run in
that folder instead of calling the API, and nothing is sent over the network:
the SDK's transport is an in-process store (`anvil_claude_code.local.LocalStore`)
that never opens a socket. Recordings stay on your machine until you choose
to share them, by copying the file or importing it into a server.

```sh
export ANVIL_RECORDER_DIR="$HOME/anvil-runs"
claude
```

Each run is one file, `<run_id>.anvil`: a recording archive in exactly the
format `GET /v1/projects/{project_id}/recordings/{recording_id}/archive`
returns. The session is planned and redacted as it is for a server (the same
plan, the same plugin and SDK policy), and the store does what the server does
with each event: it applies the server's mandatory capture policy, hashes each
event and seals the run, with the server's own code (below). So a run sealed
locally holds the same events and payloads, and the same manifest, as the same
session sealed by a server, apart from its identifiers (run, stream, event,
invocation, trace and span IDs, which each recording assigns for itself) and
timestamps. Its hashes verify with the existing tooling:

```python
from anvil_server.bundles import verify_importable_recording
recording, events, artifacts = verify_importable_recording(open(path, "rb").read())
```

`anvil export claude-eval <run_id>.anvil --out ...` reads it as it reads an
archive downloaded from a server.

- The file is written to a `0o600` temporary file in the same folder, flushed
  to disk, then hard-linked to its name, so a reader never sees half a run,
  an existing file is never overwritten, and a failed write (a full disk)
  leaves nothing behind, even across a crash. The temporary file is always
  removed.
- On a filesystem without hard links (FAT, exFAT, some SMB and FUSE mounts:
  `link` fails with `EPERM`, `EOPNOTSUPP`, `EXDEV` or `ENOSYS`), the run's
  name is instead created empty with `O_CREAT | O_EXCL` and the complete
  temporary file is renamed over it. An existing run is still never replaced
  and a reader still never sees part of a run, but the name exists, empty,
  from the moment it is claimed until the rename. A failed write removes it;
  a crash in that moment can leave the empty file, which is not a readable
  run (`flagged` and the verification tooling skip or refuse it).
- A run is held to the server's per-run storage limit, 64 MiB of stored
  payload measured as the server measures it, and to what one recording
  archive can hold (55 MiB of event data). A batch past either is refused, as
  the server refuses it with `413`, the rest of the session is lost, and the
  run seals `sealed_incomplete` with the events before it, as on the server.
  The archive limit is local only: a server seals a run past it but cannot
  export it as an archive. The server's limit on a project's unsealed bytes
  (1 GiB by default) is larger than the run limit, so it cannot bind for the
  one run a local recorder holds.
- Payload numbers are sealed as the server reads them back from its `jsonb`
  column, because that is what the server's seal and archive hash: a float
  written with an exponent and no fractional digits (`1e+20`, any float of
  magnitude 1e16 or more) becomes an integer, and `-0.0` becomes `0.0`
  (`anvil_schema.recording.jsonb_value`). Every other value is unchanged.
- The folder is created `0o700`. An existing folder that is a symlink, belongs
  to another user or is open to group or others is refused, as the plugin's
  data directory is, and so is a relative path. A refused folder, or an
  `ANVIL_PROJECT_ID` that is not a UUIDv7, records a local capture gap and
  writes nothing.
- A recording names its project in its sealed manifest, and the server imports
  it only into that project. The run is sealed under `ANVIL_PROJECT_ID` when
  set, otherwise under the fixed placeholder
  `00000000-0000-7000-8000-000000000000`
  (`anvil_claude_code.local.LOCAL_PROJECT_ID`). To import runs into a project
  later, set `ANVIL_PROJECT_ID` to that project while recording: changing the
  project afterwards would change the manifest and its hash.
- `POST /v1/projects/{project_id}/imports:verified` verifies a local run as
  it verifies any archive, and stores its events, manifest and digests as
  they are. That route accepts only `sealed_complete`, replay-eligible
  recordings, and a Claude Code recording is never replay-eligible (see
  below), so today it answers `409` for these runs, as it does for an archive
  of the same session exported from a server.

When both the server variables and `ANVIL_RECORDER_DIR` are set, each session
is recorded to both: sealed to the folder and uploaded, from one plan and one
redaction policy (which includes `ANVIL_API_KEY`), as two runs with their own
IDs. One failing does not stop the other: any error in one destination,
expected or not (a malformed `ANVIL_URL`, an `anvil-schema` too old for local
mode), becomes that destination's capture gap, recorded in
`capture-gaps.jsonl`, and the other still runs. `results/<buffer>.json` then
holds the server run's result, or its gap, with the local run's result, or its
gap, under `local`.

### Sharing the sealing code

The plugin's uploader imports the capture SDK (`anvil-schema`), not the
server. So the pure parts of the server's recording path live in the SDK
package, and the server imports them from there:

| `anvil_schema` module | Server name | What |
|---|---|---|
| `capture_policy` | `anvil_server.policy` | The mandatory capture policy, moved unchanged |
| `sealing` | `anvil_server.sealing` | `seal`, moved unchanged |
| `recording` | `anvil_server.events`, `bundles`, `capture`, `exports` | The policy step, the content hash, the per-event summary, the manifest and its digest, and the archive writer |

The server still parses events with its own model. `recording.event_document`
and `recording.stored_document` render an event as that model and the event
store do, for a recorder that has neither; `server/tests/test_shared_recording.py`
pins that both renderings, and the hashes over them, are the server's. Nothing
in the REST API, the event schema or the archive format changed; the SDK
package gains three modules, so `anvil-schema` is 1.1.0 and the plugin's `sdk`
extra requires `anvil-schema>=1.1.0`.

### Flagged local runs

```sh
PYTHONPATH=adapters/claude-code/plugin/src python3 -m anvil_claude_code.local flagged "$ANVIL_RECORDER_DIR"
```

prints one JSON object per local run holding at least one `claude_code.flag`
checkpoint (see [below](#flag-a-session-as-failed)): `run_id`, `path`,
`session_id` and `flags`, each flag's checkpoint state in order. It reads the
archives without verifying them and skips any file that is not a readable
run. `anvil_claude_code.local.flagged_runs(path)` returns the same list.

## Disable or remove

Disable or remove it with `claude plugin disable anvil-recorder@anvil` or
`claude plugin uninstall anvil-recorder@anvil`. The plugin adds no hooks to
`settings.json`; disabling it stops every hook, and the next session records
nothing and sends nothing.

## How a session is recorded

The plugin registers command hooks for `SessionStart`, `UserPromptSubmit`,
`PreToolUse`, `PostToolUse`, `PostToolUseFailure` and `SessionEnd`. Each hook
appends its payload to a per-session buffer and returns. It prints nothing,
returns no decision, and exits 0 whatever happens, so it cannot change what
Claude Code does. The one exception is an `/anvil-flag` prompt (see
[below](#flag-a-session-as-failed)): `UserPromptSubmit` blocks only that
prompt. It records nothing for any other prompt, which the transcript already
holds. `SessionStart` adds a manifest of the working tree (paths, sizes and
SHA-256 digests, not contents; `.git` skipped; at most 5,000 files, 256 MiB and
2 seconds) and the session transcript's current size. `PreToolUse` and `PostToolUse` for `Write`, `Edit`, `MultiEdit` and
`NotebookEdit` add a snapshot of the edited file.

At `SessionEnd` the hook renames the buffer into `uploading/` and starts a
detached uploader, so Claude Code neither waits for Anvil nor runs into its
`SessionEnd` hook time limit. The uploader:

1. reads and deletes the buffer, and reads the session transcript from the
   offset `SessionStart` recorded (see resumed sessions below);
2. refuses a Claude Code version older than the minimum, or malformed, and
   adds the unverified-version gap for a newer unverified one (see Claude Code
   versions above);
3. plans the events in transcript order (below);
4. creates a run (`adapter` `claude-code`) and emits the events through
   `AnvilClient`, whose redaction policy scrubs each payload before it is
   buffered or sent;
5. calls `POST /v1/runs/{id}:seal`, acknowledging incompleteness only when
   it recorded a gap or the SDK reported lost events (in local mode, seals the
   run itself and writes it to `ANVIL_RECORDER_DIR`, see
   [local mode](#local-mode-seal-sessions-to-a-folder));
6. writes `results/<buffer>.json` with the run ID and outcome.

| Event | From | Payload |
|---|---|---|
| `run.started` | uploader | `input`: session ID, Claude Code version, model, start source, end reason |
| `state.checkpoint` `claude_code.working_tree.start` | `SessionStart` | The start manifest |
| `message.created` `user` | transcript | The prompt. Meta entries (injected reminders) and tool results are skipped |
| `message.created` `assistant` | transcript | One block per event, with the message ID and model |
| `tool.requested` | `PreToolUse` | `tool_name`, `arguments` (the hook's `tool_input`) |
| `tool.completed` | `PostToolUse` | Adds `result` (`tool_response`) and `duration_ms`. For edit tools, `originalFile` (the whole file, unbounded) is dropped; the `before` snapshot holds it, bounded |
| `tool.failed` | `PostToolUseFailure`, or an `is_error` transcript result | The SDK replaces the error with a fixed marker |
| `state.checkpoint` `claude_code.file_change` | edit hooks | `tool_use_id`, `path`, `before` and `after` snapshots, `complete` |
| `state.checkpoint` `claude_code.flag` | `/anvil-flag` | `reason`, `flagged_at`, `last_message_id`, `last_tool_use_id`, see below |
| `state.checkpoint` `claude_code.working_tree.end` | uploader | The end manifest and `unattributed_changes` |
| `capture.gap` | uploader | Evidence the hooks did not record, or an unverified Claude Code version, see below |
| `run.completed` | SDK | `outcome: succeeded` once the session ended |

A tool call's request, outcome and file change share one invocation, so
sealing pairs them. Subagent (sidechain) transcript entries are not recorded.
Hook records from inside a subagent (they carry `agent_id`) are left off the
main thread, and the run gets one `capture.gap` saying subagent tool calls are
not recorded. Files a subagent changed still show in `unattributed_changes`.

A run holds only what happened after its own `SessionStart`; the earlier
conversation and its tool calls stay in the earlier run.

- A resumed session (`--resume`, `--continue`) keeps its session ID and
  appends to the transcript of the session it resumes. The uploader reads
  only the transcript entries written after the offset `SessionStart`
  recorded. A transcript shorter than that offset (replaced or truncated) is
  not uploaded; a local gap records it as unavailable.
- A forked session (`--resume <id> --fork-session`, `SessionStart` source
  `fork`) gets a new session ID and a new transcript. Claude Code writes that
  transcript after `SessionStart`, starting with a copy of the conversation it
  forked, and the copied entries keep their original timestamps. The uploader
  drops the leading entries stamped before this session's `SessionStart`. The
  copy ends at the first entry stamped at or after it, the first without a
  timestamp, or the first that calls a tool this session's hooks recorded, so
  a clock that went backwards cannot drop the session's own tool calls.
  The same cut applies to every session. Only tool calls are protected: if
  the clock steps backwards between `SessionStart` and the first prompt
  (an NTP correction), the prompts and text-only replies stamped before
  `SessionStart` and before the first hooked tool call are dropped, and no
  gap records it.
- A session killed before `SessionEnd` leaves its buffer in `sessions/`. When
  a later `SessionStart` with the same session ID arrives (a resume), the hook
  closes the dead session's buffer where the new session starts: it records
  the transcript offset and working tree at that moment as the dead session's
  end, hands that buffer to the uploader, and starts a fresh buffer. The dead
  session becomes its own run, ending with a `capture.gap` saying it ended
  without `SessionEnd`, so it is sealed incomplete. The resumed session is
  recorded as above.
- `SessionStart` with source `compact` fires inside a live session after
  compaction. It neither closes the session nor starts a new run.

A buffer that still holds more than one session start is not uploaded; a
local gap says so. `run.started` takes the model from the tool hooks, or from
the session's own replies when it made no tool calls.

Every event the plugin plans carries `replay_safe: false`. Hook capture cannot
prove a built-in tool had no other effect, and no hook can substitute a
built-in tool during replay. Only the SDK's own `run.started` and
`run.completed` carry its default. The sealed manifest is therefore always
`replay_eligibility: ineligible`.

### Flag a session as failed

Type `/anvil-flag <reason>` (or `/anvil-recorder:anvil-flag <reason>`) in a
recorded session when the agent got something wrong:

```text
/anvil-flag "broke the migration"
```

The command is a skill with `disable-model-invocation: true`, so it shows in
the `/` menu and the model cannot run it. The plugin's `UserPromptSubmit` hook
sees the prompt before the model does, appends the flag to the session buffer
and blocks the prompt, so nothing is sent to the model and nothing is added to
the conversation. Claude Code shows the block reason as the confirmation:
`UserPromptSubmit operation blocked by hook: Anvil flag recorded: broke the
migration` (in `-p` mode it is the turn's `result`). Claude Code 2.1.348 offers
no way for a plugin command to run without a model turn other than this hook;
the transcript keeps a `system` entry with the blocked prompt, which the
uploader does not upload.

The flag keeps the reason (one pair of surrounding quotes dropped, at most
4,000 characters, with `reason_truncated: true` when cut), the time and the
transcript's size at that moment. The uploader places each flag after every
transcript entry written before it, so it follows the last reply or tool call
the user saw, and emits it as a `state.checkpoint` labelled `claude_code.flag`
with no invocation:

```json
{"label": "claude_code.flag", "state": {"reason": "broke the migration",
 "flagged_at": "2026-12-17T14:15:52.229Z", "last_message_id": "msg_...",
 "last_tool_use_id": "toolu_..."}}
```

`last_message_id` and `last_tool_use_id` are the last assistant message and
tool call before the flag, `null` when there was none. Several flags are all
kept, in the order they were given. The reason is a payload string like any
other and is redacted the same way: `leaked DB_PASSWORD=...` is uploaded as
`leaked DB_PASSWORD=[REDACTED]`.

When the recorder is not configured (neither all three Anvil server
variables nor `ANVIL_RECORDER_DIR`, or `CLAUDE_PLUGIN_DATA` missing) the command still never reaches the model; the
reply is `Anvil recorder is not configured, so nothing was recorded.`, and
Claude Code carries on. A flag with no reason, or one the hook cannot write,
says nothing was recorded the same way. If the hook cannot run at all (its
Python interpreter is missing), the skill's own text reaches the model, which
is told to answer only that nothing was recorded.

Flagged runs are listed by the server's run list:

```sh
curl -H "Authorization: Bearer $ANVIL_READ_KEY" \
  "$ANVIL_URL/runs?project_id=$ANVIL_PROJECT_ID&checkpoint_label=claude_code.flag"
```

`checkpoint_label` returns the runs with at least one checkpoint carrying that
label, and only those (see [api-contract.md](api-contract.md#pagination-and-event-notifications)).
Runs sealed locally are listed with
`python3 -m anvil_claude_code.local flagged "$ANVIL_RECORDER_DIR"` (see
[flagged local runs](#flagged-local-runs)). To commit a flagged run to a
corpus, see [Add a recorded session to a corpus](#add-a-recorded-session-to-a-corpus).

### Restore data

A snapshot is `{"path", "exists"}` for a missing file, adds `kind: "symlink"`
and `target` for a link (never followed), and for a regular file adds `size`,
`sha256`, `mode` and its UTF-8 `content` up to 64 KiB. A larger or binary file
keeps its digest with `omitted: "size"` or `"binary"`. Paths are relative to
the session's working directory; a path outside it is absolute and marked
`outside_workspace`.

To restore a file to its state before a call, write `before` back (or delete
it when `exists` is false). To reproduce the call without running the tool,
apply `after`. Changes no edit tool explains, such as a `Bash` command writing
a file, appear in `unattributed_changes` with the expected digest
(`{"sha256", "size"}`, or `null` for no regular file) and an end snapshot. A
file no edit tool touched is expected as the start manifest lists it; a file
an edit tool touched is expected as its last edit's `after` left it, so a
`Bash` command that changes it later is reported too. Earlier content was never
read, so only the end state can be restored: apply each `unattributed_changes`
`after` once every edit has been applied.

A checkpoint's `complete` says whether its snapshots restore what it
describes byte for byte. The end checkpoint's `complete` is false when either
manifest is partial or an end snapshot cannot restore the end manifest's file
(its text is omitted as too large or binary, or it no longer matches the
manifest's digest). A `claude_code.file_change` checkpoint's `complete` is
false when its `before` or `after` snapshot is a regular file whose text is
omitted, or neither a file nor a link (`kind: "other"`). Redaction makes any
checkpoint incomplete: a redacted `content` holds `[REDACTED]`, is listed in
the event's `redactions` and no longer restores byte for byte, even when what
was redacted was not a secret (`const token = getTokenFromVault();` loses
its right-hand side). Redaction also applies to paths: a file named like a
credential (`token=abc123.txt`) is listed under a redacted path, which no
longer says where the file goes, and two such files can collapse to the same
path. So a checkpoint with any redaction under `/state` has `complete: false`.

### Redaction

The uploader allows `/input`, `/content`, `/arguments`, `/result`, `/state`,
`/label` and `/detail` into capture, and the SDK scrubs credential-named keys
and its built-in bearer, assignment and `sk-` patterns everywhere in them (see
[sdk.md](sdk.md#privacy-before-buffering)). The plugin adds its own patterns:
AWS access key IDs, GitHub and Slack tokens, JWTs, PEM private key blocks, the
password in URL userinfo (the whole `user:password` or `:password` before `@`,
so a password-only URL such as `redis://:pw@host` is covered), and the
configured `ANVIL_API_KEY`. These are the plugin's own rules and are not the
same as the server's [mandatory policy](capture-policy.md).

The plugin also applies a named-credential rule to every string of every
payload (`anvil_claude_code.redact`), before and after the SDK's patterns:

- A name holds a credential when one of its parts (split on `_`, `-`, `.` and
  case changes) is or ends with a credential word (`password`, `secret`,
  `token`, `auth`, `apikey` ...) or a glued pair (`secretkey`, `privatekey`
  ...). So `DB_PASSWORD`, `PGPASSWORD`, `AWS_SECRET_ACCESS_KEY`,
  `client_secret`, `GITHUB_TOKEN` and `csrftoken` do; `tokenizer`, `author`
  and `sort_key` do not.
- In `name=value` and `name: value`, with the name bare or quoted, the value
  is replaced and the name kept.
- Three passes look for values in the same text: quoted assignments, unquoted
  assignments, and a scan for a credential inside another value. Every value
  any pass finds is replaced, so a later pass only adds to what an earlier one
  found.
- The scan takes only a credential name's value. After any other name it goes
  on right after its `=` or `:`, so a credential inside that value is still
  found: `https://h/me?access_token=...`, `redirect_uri=https://app/cb?client_secret=...`,
  `#id_token=...`, `postgres://u@h/db?PGPASSWORD=...` and `env:DB_PASSWORD=...`.
- A credential nested under another, on the same line or indented on the next,
  is found too: `credentials: DB_PASSWORD="..."`, `Authorization: token="..."`,
  `token=abc&password="..."`, and YAML such as `auth:` followed by an indented
  `password: "..."` or `password: hunter2hunter`. The inner name can be replaced
  as the outer name's value (`credentials: [REDACTED]"[REDACTED]"`).
- A quoted value (`KEY="..."`, `KEY='...'`, `"name": "..."`) is replaced
  whole, spaces included, and keeps its quotes.
- An unquoted value runs to the next space, comma, semicolon or quote, and is
  replaced only from 6 characters on, so a shorter one such as
  `DB_PASSWORD=Ab1!x` is sent as it is. It includes `&` and `=`, so in a query
  string the parameters after a credential go with it.
- An HTTP auth scheme (`Basic`, `Bearer`, `Digest`, `Token` ...) after the
  name is kept and the credential after it replaced:
  `Authorization: Basic [REDACTED]`.
- A YAML block scalar (`password: |` or `>`) loses every following line
  indented deeper than its name, replaced by one `[REDACTED]` line.

This covers tool output, tool arguments, file snapshots and manifests alike,
in the uploader process before anything is sent. The server applies its own
policy again. Credentials the plugin does not recognize are sent as they are:
unquoted values under 6 characters, the part of an unquoted value after a
space, comma or semicolon, names over 128 characters, and credentials not
written as a name and value, such as `--password x` on a command line, an XML
element, a `.netrc` line or JSON escaped inside a string. Also sent as they
are, by choice, because matching them would redact far more that is not a
credential:

- abbreviations that are not credential words: `DB_PASS=`, `pw=` and `PWD=`
  (`PWD` is almost always the working directory);
- passwords glued to or following a short option: `mysql -p<password>`,
  `sshpass -p <password>`;
- separators other than ASCII `=` and `:`, such as the full-width colon `：`.

Working-tree manifests are lists of `{"path", "sha256", "size"}`, not objects
keyed by path, so a file named like a credential (`secrets.env`) keeps its
digest instead of being scrubbed as a key.

## Capture gaps and an unreachable Anvil

The plugin never invents evidence. Inside a run, the uploader emits
`capture.gap` (`reason: unknown`) when the Claude Code version is newer than
the minimum but not verified (first in the run, see Claude Code versions
above), when a transcript tool call has no hook
record (this includes a call Claude Code refuses in input validation, before
`PreToolUse` runs, such as a blocked `sleep 60` or a `Write` or `Edit` of a
file not read since compaction: its `is_error` result is in the transcript,
but the gap says `... call has no hook evidence` and the run is sealed
incomplete), when a call has no recorded outcome, when an edit is missing its
before or after snapshot, when `SessionStart` was not recorded, when a
subagent made tool calls, when a session ended without `SessionEnd` (see
resumed sessions above), or in place of an event the SDK refuses (the event
schema or the redaction policy rejects its payload, for example a non-finite
number). In the last case the run still ends and is sealed. The run is
then sealed with `acknowledge_incomplete=true` and stays `sealed_incomplete`.
Events over the 256 KiB event limit are dropped by the SDK, which reports its
own gap.

When Anvil cannot be reached, nothing about the session changes: the hooks
never talk to Anvil, and the uploader runs after them. The uploader appends a
record to `capture-gaps.jsonl` instead:

```json
{"format": "anvil-claude-code.local-gap.v1", "session_id": "...", "run_id": null,
 "reason": "exporter_failure", "detail": "Anvil did not accept the session",
 "detected_by": "sdk", "detected_at": "..."}
```

This is the plugin's own record, not a v1 capture gap
(`schemas/v1/capture-gap.schema.json`): there is no stream or sequence to point
into, and `run_id` is `null` when no run was created. `reason` and
`detected_by` take the capture-gap schema's values.

The same file records a version older than the minimum or malformed, or a missing transcript
(`unknown`), a seal Anvil did not accept (with the `run_id`), events the SDK
could not deliver, and an uploader crash (`sdk_crash`). Details are fixed
strings, never payload content or exception text. Gaps are not uploaded later.

### Local files

Everything lives under `$CLAUDE_PLUGIN_DATA/recorder`. Claude Code creates
`CLAUDE_PLUGIN_DATA` readable by everyone, so the recorder keeps its own
directory `0o700` and refuses one that is a symlink, belongs to another user
or is open to group or others. Files are `0o600`.

| Path | Holds |
|---|---|
| `sessions/<session>.jsonl` | Raw hook payloads, snapshots and `/anvil-flag` reasons while the session runs. The same data Claude Code keeps in its transcript, plus edited files' text |
| `uploading/<session>.<ns>.jsonl` | A buffer handed to the uploader, deleted once read |
| `results/<session>.<ns>.json` | Run ID, outcome and gap count, no content; in local mode also the run's path |
| `capture-gaps.jsonl` | Local capture gaps, no content |

In local mode the sealed runs are in `ANVIL_RECORDER_DIR`, not here.

A session that ends without `SessionEnd` (Claude Code killed) leaves its buffer
in `sessions/`. It is uploaded, with a capture gap, only when a session with
the same ID starts again (a resume); until then it has no local gap record.

## Add a recorded session to a corpus

A corpus committed to this repository, such as the sessions behind the
regression-case benchmark (#348) or the policy-replay demo (#354), must hold no
employer data and no real secrets. A recorded run reaches one only after you
have read everything that would be committed and approved it, in two steps.
Nothing is exported until the second step, and only with an approval naming
the run and its content hash.

```sh
anvil corpus review <run> --out ~/anvil-reviews --repo ~/src/anvil
# read ~/anvil-reviews/<run_id>.review.txt in a text editor or pager
anvil corpus add <run> --review ~/anvil-reviews --repo ~/src/anvil \
  --approve <run_id>:<content_sha256>
```

Both commands require `--repo`, the repository the corpus goes into, and
refuse without it. Its `scripts/verify.sh` (the secret scan),
`.anvil-corpus-deny` (the deny list) and `fixtures/corpus/v1` (the corpus
folder `add` writes to, unless `--corpus` names another folder inside the same
repository) are used. Nothing falls back to the current folder or to the
checkout the CLI was installed from: either may be another clone or worktree,
whose deny list is not yours, and a deny list read from the wrong place would
be silently empty.

The deny list and the unreadable-content flags are aids. **Your review is the
control**: read every field. Neither check catches, among other things:

- look-alike letters from other scripts, such as a Cyrillic `а` (U+0430) for a
  Latin `a` (NFKC normalisation does not map one to the other);
- words encoded in base64 (`QWNtZQ==`) or in more than three levels of URL
  encoding (`%25252541cme`), or written in hex;
- words split across fields, such as `Ac` in one tool argument and `me` in the
  next.

`<run>` is any of:

- a `.anvil` recording archive: a server's archive download
  (`GET /v1/projects/{project_id}/recordings/{recording_id}/archive`), a
  completed export job's archive, or a run sealed by local recorder storage;
- a run ID in local recorder storage (local mode, #465, which writes each
  run as `<run_id>.anvil` in the archive format above), read from
  `<run_id>.anvil` in `--recorder-dir` or `ANVIL_RECORDER_DIR`;
- a run ID on a server, with `--api <base URL> --project <project id>` and a
  `runs:read` token in `ANVIL_TOKEN` (or `--token`). The CLI reads the run's
  `recording_id` and downloads that archive. It only reads.

Either command first verifies the archive as the server verifies one
(`anvil_server.bundles.validate_recording_archive`: manifest, event and seal
hashes), and refuses (`invalid_recording`) an archive that does not verify, a
run with artifacts, or a run whose ID is not the one asked for.

### The review file

`anvil corpus review` writes `<out>/<run_id>.review.txt` and prints the
approval to give. The file holds the run's content, so keep it outside the
repository; `.gitignore` ignores `*.review.txt` in case it lands inside. It is
always written with mode `0o600`, also over an earlier review, and never
through a symlink or into anything but a regular file.

The review is plain text, not Markdown. Read it in a text editor or a pager,
never in a Markdown preview: a preview hides inline HTML such as `<!-- -->`
comments and collapses `<details>`, and `add` would still commit what it hid.
The file has:

- the run, recording and capture state, and the content SHA-256: the SHA-256
  of the RFC 8785 canonical JSON of what the entry would hold;
- **Secret-scan matches**: every field that matches the repository secret scan,
  the `pattern` that `scripts/verify.sh` greps every tracked file for. The CLI
  reads that pattern from `scripts/verify.sh` itself, so the two cannot drift
  apart. The script is the one under `--repo`; never the nearest `verify.sh`
  above the current folder, which may be another project's. A pattern Python's `re` would read differently from `grep -E` (a
  POSIX bracket expression such as `[[:alnum:]]`, or one `re` warns about) is
  refused (`secret_scan_unavailable`) rather than silently scanned for
  something else;
- **Deny-list matches**, see below;
- **Unreadable content**: every field (its value or any key on its path)
  holding any of:
  - a line over 500 characters;
  - a line whose runs of spaces and tabs, each 2 or more screen columns wide
    (a tab counted as 8), add up to 64 or more columns, which could push the
    rest of the line out of sight in an editor that does not wrap. A single
    space between words is ordinary text and never counts;
  - a run of 64 or more hexadecimal digits, upper or lower case. A recording's
    own digests are not flagged: a value of exactly 64 lower-case hex digits
    under a key named `sha256` or ending in `_sha256`;
  - a run of 100 or more base64 characters (letters, digits, `+`, `/`, `-`,
    `_`) mixing upper case, lower case and digits, on one line or with the
    line breaks (`\n`, `\r\n`) removed;
  - wrapped base64: consecutive pieces of 40 or more base64 characters
    (letters, digits, `+`, `/`, `-`, `_`, `=`), separated by whitespace
    (newlines, indentation, spaces) or by escaped `\n`, `\r` or `\t` inside a
    JSON string, totalling 100 or more characters and mixing upper case,
    lower case and digits. Quotes, brackets, commas, colons and semicolons
    around a piece are ignored, so `"MIIB...` in JSON or `    MIIB...` in YAML
    counts;
  - a JWT-shaped value: three base64url segments (letters, digits, `-`, `_`)
    joined by dots, not part of a longer dotted name, at least one of them 20
    or more characters long. This also flags some long dotted file names,
    such as `a_long_component_name.test.ts`.

  Neither you nor the secret scan can read such content as it is: decode it
  and review it by hand. `add` refuses the run unless `--allow-opaque <run_id>`
  names it;
- **Redactions**: every field holding `[REDACTED]`, or under a pointer its
  event's payload lists in `redactions`;
- a summary of the files touched (the paths tool calls and file-change
  checkpoints name), hosts (from URLs and email addresses), absolute paths and
  email addresses mentioned anywhere;
- **Everything that would be committed**: one entry for every JSON leaf of the
  entry's content, grouped by event, each with its location as a JSON array of
  keys and indexes, its marks (`[redacted]`, `[secret-scan]`, `[deny-list]`,
  `[opaque]`) and its JSON value, or for multi-line text each line behind a
  fixed gutter, `  | `, so no recorded line can pass for a heading, a fence or
  the end of the file. A run of more than 3 empty lines is shown as one row,
  `  ~ [N blank lines]`; the gutter differs, so a recorded line reading
  `[5 blank lines]` cannot be mistaken for one, and parsing the review gives
  back the exact text. Characters that could hide or reorder text are shown as
  `\u` escapes, and a value holding one is shown as JSON, never behind the
  gutter: every character in Unicode categories
  Cc, Cf, Co, Cn, Cs, Zl and Zp (controls, a tab included; only the newline
  that splits a value into lines is kept, bidirectional overrides, zero-width
  and other format characters, private-use and unassigned code points, line
  and paragraph separators), every space but U+0020, the variation selectors
  (U+FE00 to U+FE0F, U+E0100 to U+E01EF), the Hangul fillers (U+115F, U+1160,
  U+3164, U+FFA0), U+034F, U+17B4, U+17B5, U+180B to U+180F and the blank
  Braille pattern U+2800. In a field with a deny-list match, every combining
  mark (Unicode categories Mn and Me) right after a letter is escaped too, so
  `A\u0336cme` shows as written rather than as a struck-through `Acme`;
- the `anvil corpus add` command with the `--approve RUN_ID:CONTENT_SHA256` to
  give.

### Approval

`anvil corpus add` refuses, exits 4 and writes nothing, with one of these
codes on stderr:

| Code | When |
|---|---|
| `not_approved` | No `--approve`, or one that is not `RUN_ID:CONTENT_SHA256` for this run |
| `not_reviewed` | No `<run_id>.review.txt` in `--review` |
| `changed_since_review` | The run's content hash is not the approved hash, the review file does not show content with that hash, or a review of the run as it is now (with the current deny list) is not byte for byte the review file |
| `secret_scan_match` | A field matches the secret scan, or the entry as it would be written does, approval included |
| `deny_list_match` | A field matches the deny list, or the entry as it would be written mentions a denied word, approval included |
| `opaque_content` | The review flags unreadable content and `--allow-opaque` does not name the run |
| `no_approver` | Neither `--approver` nor a git author (`GIT_AUTHOR_NAME` and `GIT_AUTHOR_EMAIL`, or `user.name` and `user.email` from git config) |
| `already_in_corpus` | `<corpus>/<run_id>` exists, also when a concurrent `add` of the same run got there first. Published entries are never edited |
| `invalid_recording` | The archive does not verify, as above |

The entry's content is parsed back out of the review file you approved, not
taken from the run: `add` writes only what the review showed, and a field the
review did not show cannot be exported. The parsed content must hash to the
approved hash, which must be the run's current hash.

The approver is `--approver`, or else the git author, as `Name <email>`. No
other source of a name or email address is read. The entry records it, the
time of approval (UTC) and the SHA-256 of the approved review file.

The approver's name and email address are committed to the corpus, a public
fixture in a public repository, and stay in its history. A work email may
itself name your employer. If you do not want them published, pass a
pseudonymous `--approver`, for example `--approver "reviewer-1 <reviewer-1@users.noreply.example>"`.
Put your employer's domain in the deny list: `add` refuses an entry whose
approval mentions a denied word.

### The deny list

`.anvil-corpus-deny` at the root of `--repo` (or `--deny <file>`) lists one
entry a line; blank lines and lines starting with `#` are skipped. A default
deny file that exists but cannot be read, a dangling symlink included, is
refused (`deny_list_unavailable`), never treated as empty.

Entries and every string scanned are compared after NFKC normalisation and case
folding, so `Nestlé` matches its decomposed (NFD, as macOS paths record it)
spelling and `acme` matches fullwidth `Ａｃｍｅ`. For a word entry, any run of whitespace compares as one
space (path globs are matched without that folding), so `Acme Corp` also matches `Acme` and `Corp` split by a newline, a tab
or two spaces. Each string is also scanned
with JSON escapes decoded (`Nestl\u00e9` inside a tool result that is itself
JSON), percent-decoded, HTML-unescaped (up to three levels of these
together), with invisible characters removed, and with combining marks
removed (so `A\u0336cme` and `Nestle` match `Acme` and `Nestlé`).
Invisible characters are removed in two ways, and a string matches if either
form does (an entry matching both is still one match):

- squashed: whitespace other than a plain space is removed too, so `acme`
  matches `Ac` and `me` split by a newline, a no-break space (U+00A0), a thin
  or hair space (U+2009, U+200A) or a line separator (U+2028), and words on
  separate lines can be joined (`pineapple` matches `pine` and `apple` on two
  lines);
- spaced: whitespace such as a newline or a tab is kept, so `Acme\u200b`
  followed by a newline and `Corp` still matches `Acme Corp`.

Path globs are searched in both forms as well.

- An entry holding `*`, `?` or `[` is a path glob. It is searched for
  anywhere in every string and key, unanchored, not matched against tokens
  cut out of them, and also with `\` read as `/` and with shell escapes
  removed (`Acme\ Corp`):
  - `**/` is any prefix, including none; any other `**` is any run of
    characters but a line break;
  - `*` is any run of characters other than `/`, `\` and whitespace. If the
    glob itself holds a space, `*` also crosses spaces;
  - `?` is one such character;
  - `[...]` is a character class, as `fnmatch` reads one (`[!...]` negates).

  So `**/clients/*` matches `clients/plan.md` in a checkpoint,
  `cat "clients/plan.md"`, `**clients/plan.md**` in Markdown and
  `C:\Users\me\clients\plan.md`; `**/Acme Corp/*` matches
  `ls -l` output ending `Acme Corp/plan.md`; `*.internal` matches
  `curl db.internal/api` and `https://db.internal:5432`. A match anywhere
  counts, so `**/clients/*` also matches `myclients/x`: a false match is a
  refusal you can resolve by editing the deny list. The search takes time
  linear in the string's length and does not grow memory with it (one pass
  for each fixed-length piece between stars, no backtracking), so a
  multi-megabyte tool result is scanned whole: there is no length cap.
- An entry holding `/` but no wildcard is a path: a substring that must start
  at a path-segment boundary (the start of the string, or after a character
  that is not a letter, digit, `_`, `.`, `~` or `-`). A trailing `/` also
  matches the end of a segment. `acme-corp/` matches `/srv/acme-corp/x` and
  `/srv/acme-corp` but not `/srv/acme-corporate/x` or `/srv/myacme-corp/x`.
- Any other entry is a word, matched anywhere in any string or key: an
  employer or client name.

Review marks and lists every match, and add refuses the run. Matching errs
towards refusing, but it is an aid, not the control: see the known gaps at the
top of this section. The file names what must not be published, so `.gitignore`
keeps it out of the repository.

### Corpus entries

`add` writes a new folder `<corpus>/<run_id>/` (staged under a temporary name
in the corpus folder, then renamed) holding `recording.json` and
`manifest.json`; see [fixtures/corpus/v1/README.md](../fixtures/corpus/v1/README.md).
`recording.json` holds the approval and the content, which is the archive's
recording document unchanged with its recording ID, so its manifest and event
hashes still verify. `manifest.json` carries the SHA-256 of `recording.json`'s
RFC 8785 canonical JSON, as `fixtures/conformance/v1/manifest.json` does.

`anvil corpus verify <corpus folder>` checks every entry: its files, its
canonical hash, its content hash and approval, that its content rebuilds into
an archive that verifies, and the secret scan over every file.
`server/tests/test_corpus.py` verifies `fixtures/corpus/v1` in
`scripts/verify.sh`, whose secret scan also covers it.

The tests cover each refusal, `review` and `add` refusing without `--repo`
and reading the deny list from it, the deny list (words, globs searched in
relative, quoted, spaced, glued, Windows, scheme-less host and over-4096-character
strings, normalised, escaped and combining-mark spellings, a word added after
review, a word in the approver, linear time and small memory on 1 MB values),
the review being plain text that shows `<!-- -->` and `<details>` content,
escaping every invisible character, showing multi-line values behind the
gutter with long blank runs collapsed, flagging each unreadable shape,
marking redactions, a concurrent add,
the review file's permissions, and the review and export equivalence: for 400 seeded
random documents and the pinned recorded session, parsing the review gives back
exactly the content, and every exported leaf is a line of the review. The
end-to-end test takes the session pinned in `server/tests/claude_eval/recording.anvil`
(recorded by this plugin's hooks and uploader) through `review` and `add`,
verifies the entry, and runs the secrets step of `scripts/verify.sh`, unchanged,
over the corpus folder. Another fetches the run from a stand-in server on
127.0.0.1.

## Tests

```sh
PYTHONPATH= .venv/bin/python -m pytest -q adapters/claude-code/tests
```

`tests/test_recorder.py` needs no Claude Code. It drives the hook code and the
uploader against `tests/local_anvil.py`, a capture endpoint on 127.0.0.1 that
keeps runs in memory but parses, scrubs and seals them with the server's own
`Event`, `apply_policy`, `sealed_summary` and `seal`. Because stored events
have already passed the server's policy, redaction is checked on
`LocalAnvil.bodies`, the raw request bodies as the plugin sent them. One test
plants a credential for each plugin pattern, the capture key and five named
credentials in `Bash` output and an edited file, and another plants quoted,
glued, auth-scheme, YAML block and password-only URL credentials; one test per
shape plants a credential inside the value of a name that is not one (a URL
query or fragment, `env:DB_PASSWORD=`), and timing tests feed the named rule
about a megabyte of adversarial input each; a
parametrized test removes each pattern, the key pattern and the named rule in
turn and shows the matching credential then reaches the request bodies. Other
tests cover a fork's copied history, a dead session closed by its resume
(and its end tree, taken when the resume started), compaction (copied history
is cut at the first `SessionStart`, not a compaction's), redacted paths and
content, and a transcript shorter than its offset. Flag tests cover the
command's parsing, the hook's block reply when configured, unconfigured or
unable to write, each flag's place in the planned events (at the start, after
a tool call, several at the end, in a resumed session) and a redacted reason.

Unit tests in `tests/test_recorder.py` cover `version_support` for every
verified version, newer unverified versions, older versions and malformed
strings (prefixes, suffixes, leading zeros, non-ASCII digits, non-strings,
empty parts, signs, whitespace, pre-releases, parts over nine digits or past
Python's int conversion limit), and upload a session with each: a verified
version is sealed complete with no gap, a newer unverified one is sealed
incomplete with the version gap first, and an older or malformed one sends
nothing and leaves a local `unsupported Claude Code version` gap, never an
`sdk_crash` one.

`tests/test_plugin.py` drives real `claude` binaries. Every test runs once for
each version in `VERIFIED_CLAUDE_CODE`, against an installed binary of that
version found in `ANVIL_CLAUDE_CLIS` (paths separated by `:`), in
`ANVIL_CLAUDE_CLI` (one path, as the other CLI tests take it) or as `claude`
on `PATH`. A version that is not installed skips; a
network attempt fails the test. Each test validates the marketplace, adds it from inside a fresh
`CLAUDE_CONFIG_DIR` and installs the plugin. The scripted model on 127.0.0.1
calls `Write` (a file holding named credentials), `Edit` and `Bash` (which prints planted credentials, writes
a file and appends to the edited one). Isolation is the spike's: no inherited environment, a fresh `HOME`,
a dummy model key, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`, and a refusing
proxy whose every recorded attempt fails the test. The proxy only sees traffic
that honours `HTTPS_PROXY`; to rule out direct connections too, run the tests
in a network namespace with only loopback, for example
`unshare -n -r sh -c 'ip link set lo up; python -m pytest adapters/claude-code/tests'`.

- Recording produces a `sealed_complete` run whose events, invocations, file
  snapshots and working-tree manifests are checked one by one. No planted
  credential, including named ones in the edited file, appears in any request
  body the plugin sent. `Bash` appends to the edited file, and the end
  checkpoint keeps that change.
- Resuming the session with `--resume` records a second `sealed_complete` run
  holding only the new prompt and answer, with no gap.
- Forking it with `--resume <id> --fork-session` records a second
  `sealed_complete` run under the fork's new session ID, holding only the
  fork's prompt and answer, with no copied tool call and no gap.
- With Anvil on a closed port, Claude Code's exit, result, every model request
  and the final working tree equal a run without the plugin, and a
  `exporter_failure` gap is recorded with no session content.
- A disabled plugin records nothing, sends nothing to a reachable Anvil, and
  leaves Claude Code's behavior equal to a run without it.
- One session (prompts sent one at a time as stream-json) runs the scripted
  steps, then `/anvil-flag "broke the migration"` and a flag whose reason
  holds a credential, then another prompt. Both flags are confirmed without a
  model request, no model request mentions them, and the `sealed_complete` run
  holds them in order between the first prompt's last reply and the next
  prompt, the second with its credential redacted.
- `/anvil-flag` with the recorder unconfigured replies that nothing was
  recorded, exits 0, and makes no model request.
- With only `ANVIL_RECORDER_DIR` set (no Anvil server at all), the session is
  sealed to one `0o600` `<run_id>.anvil` file in a `0o700` folder, which
  `verify_importable_recording` accepts as a `sealed_complete` recording with
  the session's events and no planted credential.
- With both the server variables and `ANVIL_RECORDER_DIR` set, the run on disk
  and the run `LocalAnvil` sealed hold equal events, payloads included, once
  identifiers and timestamps are mapped, and resealing the mapped events with
  the server's code gives the server's manifest, `payload_sha256` included.

`tests/test_local_mode.py` needs no Claude Code and refuses every socket
connection (an attempt fails the test). It covers the writer (the run appears
by a link from a complete `0o600` temporary file, or without hard links by a
rename over an exclusive placeholder; an existing run is never overwritten; a
full disk leaves no file; a shared or linked folder is refused), local mode
end to end through the hook code and the uploader, the same comparison with
the server as above, a newer unverified version sealed incomplete, an
unreachable server that still leaves the local run, an unexpected error in
either destination that leaves the other's run and result, a session past the
run or archive size limit sealed as a partial `sealed_incomplete` run,
refused folders, relative paths and project IDs recorded as local gaps, what
an import would store, and listing flagged local runs.
`server/tests/test_shared_recording.py` pins the `jsonb` number rendering, and
its Postgres test checks it against a real database's read-back.

`scripts/verify.sh` does not collect `adapters/`.

Recorded verification: all nine end-to-end tests passed for each of `2.1.348`,
`2.1.349`, `2.1.350` and `2.1.351` (the newest published version on
2026-12-17), each installed into a throwaway npm prefix, run under
`unshare -n -r` with only loopback up, a fresh `HOME` and
`CLAUDE_CONFIG_DIR`, a dummy model key and the scripted local model.

## Not covered

- Model requests and responses. No hook sees them; replay must substitute the
  model endpoint as the spike describes. The undocumented `api-request*`
  transcript records are not uploaded.
- Subagents, background tasks and compaction are untested against the CLI.
- Recording a session does not make it replayable. Built-in tools cannot be
  substituted by hooks; a replay must disable them or run them in the isolated
  runner, using the restore data to set up the working tree.
