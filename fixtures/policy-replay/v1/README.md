# Policy replay golden reports

`index.json` pins evaluator version 1, `baseline.json` and `proposed.json`. For
each recording in `fixtures/conformance/v1/manifest.json` it gives either the
golden report file and its RFC 8785 SHA-256, or the `PlaybackError` the
recording raises. Together the reports cover all four kinds of change.
`cases` pins golden reports for the recordings in `recordings/`, one per
fail-closed path: a redacted tool name, a redacted argument a rule depends on,
an MCP tool, a tool completion without a request, a capture gap, and tool
completions the projection cannot tie to one request of the same tool (a second
completion of a resolved request, and a completion naming another tool).
`server/tests/test_policy_replay.py` checks that evaluation reproduces every
report byte for byte. A new evaluator version gets new files; these stay
unchanged.
