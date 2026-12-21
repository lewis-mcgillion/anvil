# Tool policy rules

A tool policy decides, for each tool call an agent makes, whether the call is
allowed, needs approval (`ask`), or is denied. Policies are written against
recorded calls so that a proposed change can be replayed over sealed
recordings before it ships (epic #350). This page defines version 1 of the
language. The schema is `schemas/policy/v1/policy.schema.json`, and the parser
is `anvil_server.policy_rules.parse_policy`.

```json
{
  "schema_version": "1",
  "default": "ask",
  "rules": [
    { "id": "no-force-push", "effect": "deny",
      "match": { "tool": "Bash", "arguments": [{ "pointer": "/command", "glob": "git push*--force*" }] } },
    { "id": "github-reads", "effect": "allow",
      "match": { "mcp_server": "github", "tool": "get_*" } }
  ]
}
```

## Precedence

Rules are evaluated in the order written, and the first rule whose `match` holds
decides. A call that no rule matches gets `default`. There are no priorities
and no specificity ordering, so reading top to bottom is the whole story.

## Matching

A rule's `match` holds when every condition it names holds. At least one
condition is required.

- `tool` is a glob over the tool's name.
- `mcp_server` is a glob over the MCP server that provides the tool. A call to
  a tool that comes from no MCP server never matches a rule that names one.
- `arguments` lists conditions on the call's arguments. Each has an RFC 6901
  `pointer` and a `glob`, and holds when the value at the pointer is a string
  the glob matches. A missing value or a non-string value does not match. All
  listed conditions must hold.

Globs match the whole string, case-sensitively. `*` matches any run of
characters, including none, `/` and newlines. `?` matches exactly one
character. A backslash makes the next `*`, `?` or `\` literal, and before any
other character it is an error. Every other character matches itself. A parsed
policy compiles each glob once, the first time a call is checked against it,
and reuses it for every later call.

## What the parser refuses

The parser refuses everything the schema does: unknown fields, unknown
effects, an empty `match`, malformed pointers or globs, a missing `default`,
an explicit `null` for an optional field (omit the field instead), and
documents over 1 MiB. Beyond the schema, it also refuses:

- duplicate keys in any JSON object, and `NaN` or `Infinity`;
- JSON nested too deeply to parse, and text that is not valid UTF-8;
- a repeated rule `id`;
- a rule with the same match as an earlier rule, which could never apply.
  Matches compare after collapsing runs of `*`, and argument conditions
  compare as a set;
- a repeated argument condition within one rule;
- a rule that matches every call (`tool` of only `*`, and no other
  condition). Use `default` for that.

Every error names its location, for example
`rules[1]: rule 'b' has the same match as rule 'a' (rules[0]), so it can never apply`.

The checks catch rule sets whose meaning is unclear on the page. They do not
prove that every rule can fire. A rule whose glob is narrower than an earlier
rule's, such as `get_issue` after `get_*`, is accepted and never applies.

The fixtures in `fixtures/policy/v1` hold the cases:

- `*.valid.json` passes both the schema and the parser.
- `*.invalid.json` fails both.
- `*.ambiguous.json` passes the schema, and only the parser refuses it.

## Replaying a policy change

`anvil_server.policy_replay.evaluate(events, baseline, proposed)` decides
every tool invocation in a recording under two policies. It classifies each
one as `unchanged`, `newly_blocked`, `newly_allowed` or `newly_needs_approval`,
named after the proposed effect when it differs from the baseline. It is a
pure function over the playback projection (`docs/playback.md`). It never
creates a job, calls the broker, or runs an agent, tool or model, and a
recording that cannot be projected raises `PlaybackError`. A recording that
projects but has no canonical hash, such as one holding an integer outside
±(2^53 - 1), raises `CanonicalizationError`. Over many runs, either one makes
that run's item carry an `error` rather than failing the whole replay, and the
error names the reason, not the recorded value.

How recorded calls are read:

- The tool name comes from the `tool.requested` event. Claude Code and the
  Agent SDK name MCP tools `mcp__<server>__<tool>`, so for those names
  `mcp_server` is `<server>` and `tool` is `<tool>`. Every other name is a tool
  from no MCP server.
- Argument pointers resolve against the recorded `arguments`, exactly as
  recorded. A falsy value such as `""`, `0`, `false`, `[]` or `{}` is
  matched as itself and never replaced by another field. Evaluation folds the
  recording with playback projection version 2, which keeps those values;
  version 1 replaced them, so a rule on a recorded `""` could fail open.

Evaluation fails closed:

- A call without a tool name is denied, and the decision is marked
  `indeterminate`.
- A call whose tool name the capture policy hid is decided the same way. The
  name counts as hidden when a `redactions` pointer covers `/tool_name` (or
  the whole payload), or when the name contains the redaction marker
  `[REDACTED]`, which credential scrubbing writes into any payload string. No
  rule is matched against the placeholder, and the default never decides it.
- The capture policy may have redacted an argument (`redactions` on the
  request). A condition on a pointer that overlaps a redacted path cannot be
  known. If the first rule not already ruled out depends on such a condition,
  the call is denied, and the decision names that rule and is marked
  `indeterminate`. A redaction of the whole payload hides every argument.
- Tool activity the projection cannot tie to a recorded request cannot be
  decided at all. The report lists each replay blocker that may hide a tool
  call under `unevaluated` (`event_id` and the projection's `reason`): a
  `tool.completed` or `tool.failed` without a matching request, a
  `capture.gap`, or an event of an unknown type. Such a report has
  `complete: false`. Blockers that cannot hide a tool call are not listed:
  an event marked replay unsafe, an invocation that never resolved (its
  request was recorded and is decided), and model activity.
- The projection ties a `tool.completed` or `tool.failed` to the latest
  request with the same `invocation_id`. A retry reuses the id, and each
  attempt is a new request resolved once, which is decided normally. A
  resolution of a request that was already resolved, or one whose `tool_name`
  differs from its request's, is ambiguous: it may record a call no request
  describes. It is listed under `unevaluated` with the reason
  `<type> for an already resolved request` or
  `<type> names a different tool from its request`, and the `tool_name` it
  records, and the report has `complete: false`.
- A recording with no terminal run event (`run.completed`, `run.failed` or
  `run.cancelled`) may have lost calls after its last recorded event. Its
  report has `complete: false`, though nothing is listed under
  `unevaluated`. The calls it did record are still decided.

The report records the evaluator version, the projection version and hash, and
the canonical hash of each policy, `complete`, a summary, one entry per
invocation, and the `unevaluated` list. The summary counts each kind of
change, the invocations with an `indeterminate` decision under either policy,
and the `unevaluated` events. Read a report with `complete: false` as unknown,
not as "no change". Its canonical hash (`report_hash`) is repeatable for a
pinned recording, pair of policies and evaluator version.
`fixtures/policy-replay/v2` holds the golden reports of evaluator version 2
for the conformance corpus, and for recordings of each fail-closed path
(`cases` in its `index.json`). `fixtures/policy-replay/v1` keeps the reports
of evaluator version 1 unchanged.

A corpus of real recorded sessions for policy replay (#354) is built with
`anvil corpus review` and `anvil corpus add`: every run is reviewed and
approved before it is committed, and must pass the repository secret scan and
a deny list. See [Add a recorded session to a corpus](claude-code-plugin.md#add-a-recorded-session-to-a-corpus).

## API and CLI

`POST /v1/projects/{project_id}/policy-replays` (scope `runs:read`) evaluates
both policies over the project's sealed runs.

- The body holds `baseline` and `proposed`, and optionally `run_ids` (up to
  100), `execution_state`, `limit` (1 to 50, default 20) and `cursor`.
- Each request evaluates one page of runs, newest run id first, and returns
  `next_cursor`. The cursor is bound to the rest of the body, so send the same
  body with the cursor.
- Each item carries the run's states and `blocks_successful_run`, which is
  true when the run succeeded and the proposed policy newly blocks one of its
  calls. It also carries the report and its hash, or an `error` when the
  recording cannot be projected or has no canonical hash. A report with `complete: false` lists what
  it could not evaluate.
- An item whose `capture_state` is `sealed_incomplete` is incomplete even
  when its report says `complete: true`: the seal knew of lost events, such
  as a capture gap or a stream with no terminal event, that the recording
  may not show.
- Each request writes one audit row of kind `replay` (reason
  `policy_replayed`) naming the evaluated runs, in the transaction that read
  their events. See [audit-and-deletion.md](audit-and-deletion.md).
- Malformed or ambiguous policies are `400`. `detail` names the policy, then
  gives the parser's message, as in `proposed: rules[0].id: ...` or
  `baseline: duplicate key 'default' in a JSON object`. A listed run that is
  not a sealed run of the project is `404`.
- Nothing is scheduled and nothing executes.

```bash
anvil policy replay --baseline current.json --proposed proposed.json \
  --api https://anvil.example.com --project "$PROJECT" --runs all --format markdown
anvil policy replay --baseline current.json --proposed proposed.json \
  --recording run-1.json --recording run-2.json
```

`--runs` takes `all` (every sealed run) or comma-separated run ids. The CLI
follows up to 1,000 pages of 50 runs, so `--runs all` covers at most 50,000
runs. For a larger run set it exits 3 without a report. Select fewer runs with
`--execution-state` or run ids. `--recording` evaluates local recording files
with no server at all. A recording file whose events cannot be read, such as
an event with no `event_id`, exits 2 with one `error:` line and no report.
`--format` is `json` (default) or `markdown`. The Markdown report puts every
recorded value (run ids, tool names, event ids and messages) in a code span
that the value cannot close, on one line. A lone surrogate is written as its
escape, such as `\ud800`. The token comes from `ANVIL_TOKEN` or `--token`.

| Exit | Meaning |
|---|---|
| 0 | The gate did not trip. |
| 1 | Bad input: an invalid or ambiguous policy, a bad option, an unreadable file, or a run the server does not know. |
| 2 | A recording could not be projected, or its decisions are unknown (`incomplete_runs`): it holds tool activity that could not be evaluated, it has no terminal run event, or the run was sealed `sealed_incomplete`. The report is still printed. This takes precedence over 4. A recording file with an event that cannot be read also exits 2, with no report. |
| 3 | The API could not be reached or refused the request, or `--runs all` selected more than 1,000 pages of runs. |
| 4 | The gate tripped. By default (`--fail-on blocked-success`) that means the proposed policy newly blocks a call in a run that succeeded. `--fail-on any-block` counts any newly blocked call, and `--fail-on never` turns the gate off. |
