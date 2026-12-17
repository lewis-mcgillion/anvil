# Recorded-session corpus

Sealed runs recorded with the Claude Code recorder, each reviewed and approved
by a person before it was committed. The workflow is in
[docs/claude-code-plugin.md](../../../docs/claude-code-plugin.md#add-a-recorded-session-to-a-corpus).
Entries are added only by `anvil corpus add`, never by hand.

Each entry is a folder named by its run ID, holding two files:

- `recording.json`: `corpus_entry_version`, `fixture_id` (the run ID),
  `content_sha256`, `approval` (`approver`, published here with its name and
  email address, `approved_at`, `content_sha256`
  and `review_sha256`, the SHA-256 of the review file that was approved) and
  `content`. `content` is the run's recording ID and its recording document,
  unchanged from the archive, so it rebuilds into an archive whose manifest and
  event hashes verify. `content_sha256` is the SHA-256 of `content`'s RFC 8785
  canonical JSON.
- `manifest.json`: like `fixtures/conformance/v1/manifest.json`, the SHA-256
  of `recording.json`'s RFC 8785 canonical JSON (not its file bytes).

An entry is published once and never edited. A run that must change is a new
run with a new entry. Verify the corpus with:

```sh
PYTHONPATH=server:sdk/python python3 -m anvil_server.cli corpus verify fixtures/corpus/v1
```

`server/tests/test_corpus.py` verifies this folder in `scripts/verify.sh`,
whose secret scan also covers every file here.
