# Recorded playback

Playback answers one question: *what did this run actually do?* It is a pure
read over immutable stored events. Playback never loads an agent, calls a
tool, contacts a model provider or schedules a job — see
[`docs/threat-model.md`](threat-model.md) objective **O1**.

Because that guarantee is invisible in a payload, every playback response —
REST and CLI alike — carries explicit mode labels:

```json
{
  "mode": "recorded_playback",
  "executes_agent_code": false,
  "executes_tools": false,
  "contacts_model_provider": false,
  "schedules_jobs": false
}
```

A client can therefore *prove* which execution mode produced a result rather
than trusting the server. The server-side tests enforce this with tripwires: a
broker that raises on any call and job-queue methods monkeypatched to raise, so
the suite fails if playback ever schedules or calls out.

## Projection

A projection is a deterministic fold over a recording's events, pinned by
`projection_version`. Supported versions are advertised by the API; an
unsupported version is refused rather than approximated.

| Version | Status | What it reads |
|---|---|---|
| `1` | Default, frozen | Message `text`, capture-gap `dropped_events`, fault `kind` and `target`. Arguments and results fall back to `request`/`response` when falsy, so `0`, `false`, `""` and `[]` project as the other field or `null`. |
| `2` | Opt in with `projection_version=2` or `--projection-version 2` | The names schemas/v1 and the SDK emit: message `content`; capture-gap `after_sequence`, `expected_count` and `detail`; fault `fault_type` and `target_invocation_id`. Arguments and results are taken when present, so falsy values are kept. |

Version 1 never reads a message's `content`, so two runs that differ only in a
message hash the same under it. Use version 2 to verify that a recording's
payloads are unchanged. Version 1 output and its published golden hashes are
unchanged, and it remains the default in the API, the CLI and `openapi.yaml`.
The legacy `/projects/{project_id}/recordings/{recording_id}/projection` route
accepts only version 1.

Ordering is derived from **causality and sequence, never arrival order and
never wall-clock time**. `occurred_at` is presentation metadata: a test
reverses every timestamp in the corpus and asserts the projection hash is
unchanged. Events are ordered by a topological sort over `parent_event_ids`
with a deterministic tie-break of `(stream_id, sequence, event_id)`.

A recording that cannot be projected **fails closed** with an explicit error
rather than producing a partial answer:

| Condition | Error |
| --- | --- |
| A parent event id is not present | `MissingParentError` |
| Causal parents form a cycle | `CausalCycleError` |
| A stream's sequence has a gap or duplicate | `SequenceError` |

Facts playback cannot establish are reported as **replay blockers** rather
than guessed. For example, a `model.chunk` whose invocation was never
requested is recorded as a blocker; its content is deliberately not attributed
to an invocation.

### Chunk payloads

Streamed content uses the `chunk` and `chunk_index` fields published in
[`schemas/v1`](../schemas/v1). These are the fields the capture SDK and the
Google ADK adapter emit, and the fields playback and stream reconstruction
read. A regression test asserts all four agree, because a producer/consumer
field-name split silently drops streamed content from every projection.

Stream reconstruction checks each invocation's `chunk_index` values against
their causal order. A missing, duplicate or out-of-order index marks the
stream `truncated` and adds `chunk_gaps`, which names each index and its
problem (`missing`, `duplicate` or `out_of_order`, with the chunk's
`event_id` where one exists). A duplicate chunk is dropped, so its text is
never presented twice. A stream whose indexes run contiguously from 0 has no
`chunk_gaps` and reconstructs exactly as before. A chunk without an index is
presented as recorded and is not checked. An index that is not a
non-negative integer makes the stream unreconstructable.

## REST interface

Both endpoints require the `runs:read` scope and are project-scoped.

```
GET /v1/projects/{project_id}/runs/{run_id}/projection
    ?cursor=<event_id>&projection_version=1
GET /v1/projects/{project_id}/runs/{run_id}/streams
    ?projection_version=1
```

`projection` returns the fold, its canonical `projection_hash`, the current
`position`, and a `next_cursor` for forward paging. Omitting `cursor` projects
the whole recording. A seek folds the ordered prefix up to the cursor. For a
sealed run, whose events can no longer change, the server keeps the ordered
events in memory between requests, least recently used first out, up to
200,000 events across runs. Every request still checks authorization and that
the run exists before using them. `streams` returns the
reconstructed presentation per invocation: the text a user saw, its frames and
whether the stream was `truncated`. The full `text` appears once per stream.
Each frame carries only its own `delta`, its `index` and its presentation
`offset`; the text shown at frame *i* is the concatenation of the deltas of
frames `0..i`. Repeating the cumulative text in every frame made a response
grow with the square of the stream's length.

Failure responses use the standard problem shape, where the stable identifier
is in `code` (`type` stays `about:blank`):

| Status | `code` | Cause |
| --- | --- | --- |
| 400 | `unsupported_projection_version` | Unknown `projection_version` |
| 400 | `invalid_cursor` | Cursor is not an event in this recording |
| 401 | `unauthenticated` | Missing or invalid bearer token |
| 403 | `forbidden` | Token lacks `runs:read` for this project |
| 404 | `not_found` | No such run in this project |
| 422 | `unprojectable_recording` | Recording fails closed (table above) |
| 422 | `unreconstructable_stream` | A chunk has no invocation or a non-string payload |
| 503 | `not_ready` | Database unavailable |

## CLI

The CLI is installed as `anvil` (`anvil_server.cli:main`).

```sh
# Project a recording held on disk and print its canonical hash.
anvil playback projection --recording run.json

# Stop at a specific event.
anvil playback projection --recording run.json --cursor <event_id>

# Reconstruct what the user saw.
anvil playback streams --recording run.json --transcript

# Replay the stream frame by frame.
anvil playback play --recording run.json --speed 4

# Fail CI if a recording no longer projects to a known hash.
anvil playback verify --recording run.json --expect <sha256>
```

Read from a live server instead of a file with `--api`, `--project` and
`--run`. The CLI issues `GET` requests only; it has no code path that writes.
The list-events endpoint is paginated, so the CLI follows `next_cursor` to the
end of the recording — projecting a single page would silently truncate the
result. A repeated or non-string cursor is treated as a server fault rather
than looped on, and paging is bounded.

Supply credentials via the `ANVIL_TOKEN` environment variable in preference to
`--token`, and note that a token is never echoed into output.

`--recording` and `--api` are mutually exclusive, and `--api` accepts only
`http`/`https` URLs, so a recording source cannot be redirected at a local
file.

Every failure is reported as one `error:` line on stderr with the exit code
below, never as a traceback. `--speed` takes 0 (emit immediately) or a value
from 0.01 to 1000. `--expect` takes the bare hex hash or `sha256:<hex>`.

### Exit codes

CI pipelines branch on these, so they are stable:

| Code | Meaning |
| --- | --- |
| 0 | Success |
| 1 | Usage error — unreadable or non-UTF-8 file, bad option, unknown cursor |
| 2 | The recording could not be projected or reconstructed, including an event that lacks `event_id`, `stream_id`, an integer `sequence` or a string `type`, or whose `payload` or `parent_event_ids` has the wrong shape |
| 3 | The API rejected the request or could not be reached |
| 130 | Interrupted by the operator |

### Timing, cancellation and cleanup

`anvil playback play` reports recorded timing using a **simulated clock**; it
never sleeps against the wall clock, so it cannot hang a pipeline. A test
replaces `time.sleep` with a function that raises to enforce this. Frame
identity is independent of `--speed`.

Each playback session is entered as a context manager and released on every
path, including interrupt. `SIGINT` exits `130`, and a closed downstream pipe
exits `0` rather than raising `BrokenPipeError`.

## Determinism and conformance

ANVIL-036 publishes the guarantee that *the same recording projects to the
same hash everywhere*. The language-neutral corpus lives in
[`fixtures/conformance/v1`](../fixtures/conformance/v1); its projections are
pinned in `projections.json`, which records for each fixture:

* `projection_hash` — the canonical hash of the complete projection,
* `position_hashes` — the hash after every prefix, so cursor seeking is pinned
  too,
* `event_count`,
* or, for a recording that must fail, `projectable: false` and the error type.

Hashes are SHA-256 over the [RFC 8785](https://www.rfc-editor.org/rfc/rfc8785)
canonical JSON form of the projection. Canonicalization is implemented
dependency-free in `anvil_server.canonical` and fails closed on NaN, infinity,
integers beyond 2^53−1, non-string keys, unpaired surrogates and cycles.

The conformance tests assert the published hashes are unchanged when the input
is shuffled, when every timestamp is reversed, when the host time zone and
locale change, when `PYTHONHASHSEED` varies across subprocesses, and when the
projection is repeated within one process. They also assert the goldens are
actually *sensitive*: mutating a payload or dropping an event must change the
hash or fail closed.

`missing-events` is published as a **rejection**: a recording with a capture
gap is not projectable, and that is part of the contract rather than a bug.

### Changing a golden

Regenerate deliberately:

```sh
UPDATE_GOLDEN=1 python -m pytest server/tests/test_playback_conformance.py
```

A golden changing for an existing fixture is a **compatibility event**:
`projection_version` must be incremented, because downstream consumers may
have stored the previous hash. See [`docs/compatibility.md`](compatibility.md).

## Known limitations

* Playback reads events that are already stored; it does not seal, import or
  repair a recording.
* `anvil playback play` renders text chunks. Non-text streamed content is
  rejected rather than rendered as a guess.
* The CLI's `--api` source reads a run's events in one request and does not
  page; very large recordings are better projected server-side.
