# From a failed Claude Code session to a regression case

This tutorial takes a Claude Code session that went wrong, records the
corrected session with the [`anvil-recorder` plugin](../claude-code-plugin.md),
exports it with [`anvil export claude-eval`](../claude-plugin-eval.md) as a
`claude plugin eval` case, commits the case, and shows it failing on the plugin
that caused the failure and passing on the fix.

It runs from a fresh clone with no provider key, because the model is a
**scripted stand-in**, not Claude. Read [With a real model](#with-a-real-model)
for what changes when you do this with your own sessions.

## What you need

- A clone of Anvil, Python 3.10 or newer, `git` and `bash`, on Linux or macOS.
- For the steps that run Claude Code: the `claude` CLI, version **2.1.351**,
  the version the case format was verified against
  (`anvil_server.claude_eval.SUPPORTED_CLAUDE_CODE`). The steps before
  [Show the case failing, then passing](#show-the-case-failing-then-passing)
  need no `claude`.

## The example

`examples/claude-code-regression` is the example repository:

| Path | What it is |
|---|---|
| `plugin/` | `stock-notes`, the plugin under test. Its one skill tells the agent how to handle a stock check |
| `inventory-tools.json` | The saved `tools/list` response of the `inventory` MCP server the agent uses |
| `model.py` | The scripted stand-in for the model, served on 127.0.0.1 |
| `claude-standin` | Runs `claude` against the stand-in with a clean environment, a fresh `HOME` and `CLAUDE_CONFIG_DIR`, a dummy key and `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`, so none of your credentials or settings are used. Your own proxy settings are not passed on either: the proxy is pinned to `http://127.0.0.1:9`, where nothing listens, so any request that is not for the stand-in fails instead of leaving through your proxy |
| `session.py` | Records the session the stand-in makes with the plugin as it is |

The stand-in is not a model. It plays one of two fixed scripts and picks one
by a single rule: when the `stock-notes` skill's description says to "look up
the SKU", it calls the inventory `lookup` tool first; otherwise it goes
straight to the files. That rule exists only so that a fix to the plugin
changes what the stand-in does, as a fix to your plugin changes what Claude
does.

The failure: asked to "Check stock for SKU A, then update notes.txt and write
summary.txt.", the agent writes "SKU A is available" to `summary.txt` without
ever looking SKU A up.

## Set up

From the root of your Anvil clone, install the server and capture SDK, which
provide the `anvil` command and the recorder's uploader (CI's
`scripts/verify.sh` creates the same `.venv`):

```sh setup
python3 -m venv .venv
.venv/bin/python -m pip install -q -e ./sdk/python -e ./server
```

Copy the example into a repository of its own:

```sh
export ANVIL="$PWD" PATH="$PWD/.venv/bin:$PATH"
DEMO="$(mktemp -d)/stock-notes"
cp -R "$ANVIL/examples/claude-code-regression" "$DEMO"
cd "$DEMO"
git init -q
git add .
git commit -qm "stock-notes plugin 0.1.0"
```

## Record the failed session

```sh
python session.py --out ../failed.anvil
```

```json
{"recording": "sealed_complete", "tool_calls": ["Read", "Edit", "Write"]}
```

`session.py` runs no Claude Code. It feeds the stand-in's tool calls to the
recorder's own hooks and uploader, which upload them to an in-memory capture
endpoint that scrubs and seals them with Anvil's server code, and it writes the
sealed recording archive. The recording shows the failure: the session wrote
`summary.txt` with no `mcp__inventory__lookup` call.

Do not export this recording. A case checks that the agent repeats the
recorded calls, so a case made from the failed session would pass only while
the bug is there.

## Fix the plugin

The skill never says to look stock up. Add that to its description and steps:

```sh
cat > plugin/skills/stock-notes/SKILL.md <<'EOF'
---
name: stock-notes
description: Use when asked to check stock for a SKU. Look up the SKU with the inventory lookup tool first, then record the check in notes.txt and write a one-line summary.txt.
---

When asked to check stock for a SKU:

1. Look up the SKU with the inventory `lookup` tool. Never report stock you did not look up.
2. Update `notes.txt` with the check.
3. Write a one-line `summary.txt` saying whether the SKU is available.
EOF
```

## Record the corrected session

```sh
python session.py --out recordings/stock-check.anvil
```

```json
{"recording": "sealed_complete", "tool_calls": ["mcp__inventory__lookup", "Read", "Edit", "Write"]}
```

The session now looks SKU A up before it touches a file.

## Export and commit the regression case

```sh
anvil export claude-eval recordings/stock-check.anvil --out plugin/evals \
  --case-name stock-check --tools inventory=inventory-tools.json
```

This writes the case to `plugin/evals/stock-check/` (`case.yaml`, the
`scaffold.sh` that restores `notes.txt` as the session found it, and
`anvil-export.json`) and a fixed mock for the `lookup` tool to
`plugin/evals/mocks/inventory/`. The case's graders require exactly the
recorded calls, in order, with the recorded inputs, and the mock answers the
`lookup` call with the recorded result, so no inventory server is started.
Export prints the files it wrote and the tools to grant.

Commit the case and the recording on their own, leaving the fix uncommitted
for now:

```sh
git add plugin/evals recordings
git commit -qm "Add the stock-check regression case"
```

## Show the case failing, then passing

These steps run Claude Code, against the stand-in. Start it, and check that
the plugin is packaged as Claude Code expects:

```sh needs-claude
python model.py start
./claude-standin plugin validate --strict ./plugin
```

Set the fix aside and run the case against the plugin that failed:

```sh needs-claude
git stash -q
status=0
./claude-standin plugin eval ./plugin --trust-plugin --no-publish --mocks record --ablation none \
  --scaffold --allow-tools Edit Write mcp__inventory__lookup --json ../before.json || status=$?
echo "claude plugin eval exited $status"
```

It exits 1: the agent made no `lookup` call, so the graders
`call-1-mcp__inventory__lookup`, `count-mcp__inventory__lookup`, `order-1`
and `recorded-calls` fail. `../before.json` holds the report. The case reproduces
the failure.

Bring the fix back, run the case again, and commit the fix:

```sh needs-claude
git stash pop -q
./claude-standin plugin eval ./plugin --trust-plugin --no-publish --mocks record --ablation none \
  --scaffold --allow-tools Edit Write mcp__inventory__lookup --json ../after.json
git commit -qam "stock-notes: look up stock before writing the summary"
python model.py stop
```

It exits 0: every grader passes, and the `lookup` call was answered by the
mock with the recorded result. The repository now holds the plugin, its fix
and the regression case that guards it. Run the same `claude plugin eval`
command in your CI.

The options matter:

- `--mocks record` serves the recorded results from `plugin/evals/mocks/`.
  Never add `--allow-real-servers`: it would start real MCP servers, which a
  regression run must not reach.
- `--scaffold` runs the generated `scaffold.sh`, which only writes the files
  the session edited, with their recorded contents. Without it `Edit` finds no
  `notes.txt` and the case fails.
- `--allow-tools` grants exactly the tools `anvil-export.json` lists. `Write`
  and `Edit` stay inside the case's working directory. `Bash` is never
  granted, and a recording that used it is not exported.
- `--trust-plugin` answers the first-run trust prompt, which CI cannot.

## With a real model

The stand-in replaces three things a real workflow has:

1. **The session.** You run Claude Code yourself, with your own model, and
   install the recorder from your Anvil clone:

   ```text
   claude plugin marketplace add ./adapters/claude-code
   claude plugin install anvil-recorder@anvil
   ```

   With `ANVIL_URL`, `ANVIL_API_KEY` and `ANVIL_PROJECT_ID` set, every session
   is uploaded to your Anvil server and sealed when it ends (see
   [the recorder](../claude-code-plugin.md)). `session.py` does what those
   hooks do, for a session that never ran. The recorder is verified on Claude
   Code 2.1.348 to 2.1.351 and the case format on 2.1.351. A session from a
   newer version is uploaded but sealed incomplete, so it cannot be exported;
   one from an older version is not uploaded.
2. **The recording.** You download the corrected session's archive with
   `GET /v1/projects/{project_id}/recordings/{recording_id}/archive` instead of
   writing it with `session.py`. Only a `sealed_complete` session with one
   prompt, using `Read`, `Edit`, `Write` and MCP tools, can be exported; the
   [refusals](../claude-plugin-eval.md#refusals) list the rest.
3. **The model in the eval.** `claude plugin eval` calls the model `claude` is
   configured with, so run it directly instead of through `claude-standin`.
   The graders never call a model, but the agent under test does, and a real
   model may take another path to the same result. The case accepts only the
   recorded calls, so it fails if the agent does the right thing differently;
   record a new session and export it again when that is intended.

## How this tutorial is tested

`tests/test_claude_code_tutorial.py` runs the `sh` blocks of this page in
order, in a temporary directory, with no inherited environment and a fresh
`HOME`. The `setup` block is the one it does not run: CI's
`scripts/verify.sh` has already created `.venv`.

- In CI, which has no `claude`, every block up to the commit of the case runs,
  and the exported case is compared with the golden export of the same session
  (`server/tests/claude_eval/golden`).
- The `needs-claude` blocks run only where `claude` 2.1.351 is installed
  (`claude` on `PATH`, or `ANVIL_CLAUDE_CLI`), and are skipped only when it is
  not, or is another version. They must show the case failing and then passing.
- Every run of `claude`, the version check included, goes through
  `claude-standin` and is confined: the test runs it with `unshare -rn` in a
  network namespace whose only interface is loopback (`ip link set lo up`).
  There the stand-in's proxy is a local proxy that refuses and records every
  request (`STANDIN_PROXY`, which replaces the pin and must itself be on
  127.0.0.1), a resolver on loopback records every DNS lookup, and a
  connection or datagram to any other address has no route and is counted
  (`OutNoRoutes` in `/proc/net/snmp`). Any such attempt fails the test. The
  confinement needs `unshare` (util-linux), `ip` (iproute2) and unprivileged
  user namespaces. Where `claude` is installed but cannot be confined, the
  test fails rather than run it unconfined.
