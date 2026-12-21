# Policy replay golden reports, evaluator version 2

`index.json` pins evaluator version 2, `baseline.json` and `proposed.json`.
`baseline.json` is the version 1 baseline. `proposed.json` is the version 1
proposal plus `no-raw-shell`, a rule on the whole argument (pointer `""`).

For each recording in `fixtures/conformance/v1/manifest.json`, `reports` gives
either the golden report file and its RFC 8785 SHA-256, or the
`PlaybackError` the recording raises. `cases` pins a golden report for each
fail-closed path. The version 1 cases read their recordings from
`../v1/recordings`. Two cases are new in version 2:

- `empty-argument`: a call recorded with the argument `""`. Version 1 read it
  as missing and missed `no-raw-shell`. Version 2 matches it as recorded and
  denies the call.
- `missing-terminal`: a recording with no terminal run event. Its call is
  decided, and the report has `complete: false`.

Compared with version 1, every earlier report keeps its decisions, summary
and `unevaluated` list. `server/tests/test_policy_replay.py` checks that
evaluation reproduces every report byte for byte. A new evaluator version gets
new files; these stay unchanged.
