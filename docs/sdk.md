# Python capture SDK

The capture-only SDK ships alongside the frozen validators in the
`anvil-schema` distribution. Install with `pip install ./sdk/python`, or
`pip install -e './sdk/python[test]'` for development. Python 3.10 or newer
is required. `anvil` and `anvil_schema` ship PEP 561 type markers. Importing
the package requires no credentials and starts no threads; constructing a
client starts one exporter worker.

## Capture

```python
from anvil import AnvilClient, RedactionPolicy

with AnvilClient(
    "http://127.0.0.1:8080/v1",
    api_key="project-capture-write-key",
    project_id="018f3c4a-9c6b-7c2e-9f5a-2d1f0b9a8c7d",
    redaction=RedactionPolicy(
        allow=("/content", "/arguments", "/result"),
        deny=("/arguments/customer/password",),
        patterns=(r"customer-secret-[A-Za-z0-9]+",),
    ),
) as client:
    with client.run("inventory-agent") as run:
        parent = run.message("user", "Check inventory")
        with run.span(parent_event_ids=(parent,)):
            run.tool_requested("inventory.lookup", {"sku": "ABC"})
            # Application code owns the actual invocation, not the SDK.
            run.tool_completed("inventory.lookup", {"sku": "ABC"}, {"available": True})
    client.flush(timeout=5)
```

`AsyncAnvilClient` has asynchronous client context management, `flush` and
`close`; use `async with client.run(...)` for nonblocking run creation.
Hooks themselves are synchronous local operations: they sanitize, validate
and enqueue without network waits. A run the client creates records on the
stream the server registered for it, and every event batch is sent with the
client's `project_id`.

To attach to a run created through the API instead, pass both identifiers
that `POST /v1/projects/{project_id}/runs` returned. The server accepts events
only on streams it registered, so `run_id` without `stream_id` (or the
reverse) raises `ValueError` before any request is made. Attach only to a run
that has no events yet; resuming a run that already has events is not
supported.

```python
created = ...  # the JSON body of POST /v1/projects/{project_id}/runs
with client.run("support-agent", run_id=created["id"], stream_id=created["stream_id"]) as run:
    run.message("user", "hello")
```

Run contexts emit `run.started` and a successful or failed terminal event,
but **do not seal a recording or claim complete capture**. Sealing remains
an explicit server operation. `current_run()` uses task-local ContextVars.
Nested contexts restore the parent on exceptions and cancellation. Child
asyncio tasks inherit the context: finish them before exiting the run.
Contexts cannot be reused or shared as context managers across tasks.

Use one `run.span()` for each logical model/tool invocation, with its request,
chunks and terminal hook inside it. Each span supplies fresh invocation and
span IDs, optionally naming causal parent event IDs. Nested spans restore
their outer invocation. Set `trace_id` to correlate with application-owned
tracing. To correlate spans that OpenTelemetry already records, see
[OpenTelemetry correlation](#opentelemetry-correlation).

Hooks include `message`, `model_requested`, `model_chunk`, `model_completed`,
`model_failed`, `tool_requested`, `tool_completed`, `tool_failed`, and
`checkpoint`. `emit(type, payload)` supports other frozen event shapes,
subject to the same policy and validation. UUIDv7 IDs and UTC timestamps
are generated locally. Delivery sequences are separate per stream, not a
global order. This SDK never invokes tools, models, subprocesses or replay.

## Privacy before buffering

Context inputs and hook payloads are sanitized **before SDK retention,
validation, serialization, queueing or HTTP transmission**. The exporter
sees only detached sanitized copies. Later mutation of application input
cannot change queued evidence.

Top-level fields are allowlisted by frozen event type. Arbitrary content
(`input`, `output`, `content`, `request`, `response`, tool arguments/results,
state, fault parameters, labels and details) is omitted by default. Opt in
only the payload-relative RFC 6901 pointers you intend to capture. An allow
pointer includes descendants; deny pointers take precedence, support escaped
object keys and array indices, and have no wildcard semantics. Nested object
allowlists omit unselected siblings. Unknown top-level fields are discarded.

Credential-shaped keys (authorization, cookies, passwords, secrets, tokens,
API keys and credentials) are recursively scrubbed even in allowed data.
A key is credential-shaped when any of its words names a credential, the rule
the server uses (`access_token`, `X-API-Key`, `client_secret_jwt`,
`password_confirmation`, `private_key_pem`). Words split on case changes and
digits, so `apiKey2` and `new_password1` count too, and plurals count
(`api_keys`, `refresh_tokens`, `secrets`, `cookies`). The exception is `tokens`
as a usage count: it is kept when it is the first word or every word before it
is a usage word such as `max`, `input`, `output`, `total`, `prompt`,
`completion`, `reasoning` or `cached`, so `max_tokens`, `input_tokens` and
`cache_read_input_tokens` are kept while `access_tokens` is scrubbed. Numbers
before it are skipped. A word that ends in `password`, `passwd`, `secret` or
`token` counts as well, as do the words `mysql pwd`, so environment names such as
`PGPASSWORD`, `MYSQL_PWD` and `GITHUBTOKEN` are scrubbed. Three Anthropic usage keys are kept as well, each only with
exactly these words before `tokens`: `budget_tokens`, `thinking_tokens` and cache
usage by lifetime, `ephemeral_<digits><s|m|h|d>_input_tokens`
(`ephemeral_5m_input_tokens`, `ephemeral_1h_input_tokens`). Words after `tokens`
that name no credential are kept, as for every usage key, so
`thinking_tokens_value` and `max_tokens_jwt` are kept. Ephemeral tokens are a credential, so
`ephemeral_tokens` and `cached_ephemeral_tokens` are scrubbed, as are
`max_thinking_tokens`, `1p_tokens` and `max_5m_tokens`. Words that
merely contain a credential word are not credentials, so `tokenizer`,
`secretary` and `passwordless` are kept. A key whose
last word says it describes a credential rather than holds one (`count(s)`,
`limit(s)`, `budget`, `usage`, `length`, `size`, `total`, `enabled`, `disabled`,
`required`, `shown`, `banner`, `policy` or `type`) is also kept, so
`prompt_token_count` and `cookie_banner_shown` survive.
Built-in patterns scrub bearer credentials, inline `name=value` and
`name: value` assignments whose name ends in `password`, `passwd`, `secret`,
`token` or `api_key` (`DB_PASSWORD=...`, `client_secret: ...`) or that the key
rule above calls a credential (`AWS_SECRET_ACCESS_KEY=...`, `password_hash: ...`,
`auth=...`, while `token_count=...` is kept), and `sk-` keys. Every rule,
custom patterns included, reads the string as it was captured. Once any of them
matches, the slices the server's own value scrub would replace are added, and
all the slices are replaced at once. So a custom pattern removes everything it
matches, and no rule can cut a credential's name from its value
(`Authorization: Basic ...`, `password_hash="a b c"`) and leave the server
unable to find it. Custom regular expressions also scrub metadata,
values and matching object keys. This is not a universal secret detector:
configure domain-specific patterns before opting content in. Invalid JSON,
nonfinite captured numbers and invalid schema shapes fail explicitly.
Omitted values need not be JSON-serializable.

Exception text is never stringified or captured. Failed hooks record a
generic code and redacted message. **Streaming chunks are always omitted**,
even if `/chunk` is allowed: credentials can straddle chunk boundaries and
cannot safely be scrubbed fragment by fragment without raw buffering.
Capture a sanitized full response separately if needed. Redaction pointers
force `payload.replay_safe=false`; omissions are never claimed replayable.
Error and chunk evidence is intentionally replay-ineligible.

## Bounds, retries, errors and cleanup

A client survives `os.fork()`. The child gets its own exporter worker and an
empty queue: anything queued before the fork is sent by the parent alone, so
it is delivered once. `multiprocessing` spawn mode starts a fresh interpreter
and needs its own client.

`ExporterConfig` defaults to 2,000 events / 16 MiB including in-flight data,
with at most 500 events / 4 MiB per same-run, same-stream batch. The server
measures each event as its own re-serialization, which is slightly larger than
the SDK's encoding, so the exporter budgets `SERVER_EVENT_OVERHEAD` (64) extra
bytes per event against both limits. Events within that allowance of 256 KiB
are dropped with a `size_limit` signal. The event path never waits
for queue space. Overflow emits a static `CaptureWarning`, increments sticky
loss counters and reserves out-of-band `capture.gap` evidence, retained
separately from the data budget. Each stream that loses an event gets a
pending marker of its own, however many other streams hold one, and later
losses merge into it. A stream whose loss had no marker would reach the server
contiguous and seal complete (#518). A stream's loss is never folded into
another stream's marker: the server may reject that stream, and the loss
would go unrecorded (#520). Pending-gap memory is therefore not capped: it
grows with the number of streams that have lost events and whose markers are
not yet sent or spooled, one marker per stream. A pending marker keeps only
the dropped event's identifiers, its position, reason and count, and is built
into an event only when it is sent or spooled: about 0.7 KiB per stream
(measured on CPython 3.13; 2.6 KiB before #520), so about 14 MiB for 20,000
lossy streams. The table empties as the worker delivers markers.

The worker sends immutable JSON with an `Idempotency-Key`. Timeouts,
transport errors, 429 and 5xx retry identical bytes and keys, at most three
attempts by default. Each event batch attempt gets a socket timeout scaled
to its body, `max(request_timeout, request_timeout_per_mib * MiB)`: one second
for bodies up to 512 KiB and two seconds per MiB above that, so a full 4 MiB
batch gets eight seconds. Run creation keeps the flat one-second
`request_timeout`. Responses are bounded to 64 KiB. Retry-After seconds and
HTTP dates are honored, with exponential backoff and jitter; if the wait exceeds the five-second
default retry-delay budget, capture fails instead of retrying early or
stalling the application. 4xx conflicts, redirects and malformed
acknowledgements are explicit failures, not unchanged retries. Positive
acknowledgements must account for every event as accepted or duplicate.

The server answers a batch only after it has validated, redacted,
hashed and stored all of it, so its time grows with the batch. Measured on the
in-process server against PostgreSQL (issue #492), batches with bodies of
at least 3,500,000 bytes (mean body 4.05 to 4.15 MB per workload) of realistic
events (10 KB messages, JSON tool arguments, model responses) took 1.4 to
1.7 s at p50 and up to 1.83 s at p95, about 0.46 s per MiB; the mandatory
redaction pass is 70 to 83% of that. Smaller batches were not measured.
Since #500 that pass takes about 55% less time with the same output:
`benchmarks/redaction.py` times `enforce` alone, in process, on 4 MB
batches of 10 KB messages, JSON tool arguments, model responses, log lines
and shell commands, and in one 4 vCPU container its batch p50/p95 went from
1144/1158 ms to 516/527 ms. The server's ingest was not measured again, so
the timeout below still allows for the slower policy. A
flat one-second timeout therefore expired before a full batch could be
answered, and the retries resent the whole batch until it was dropped. For
those full batches, two seconds per MiB gives more than four times the
measured p95, for a loaded server or a slower but correct policy, while a
small request to a server that does not answer still fails within
`request_timeout`. A failure is not hidden: the longest a full batch can
wait per attempt is eight seconds, and `max_attempts` still bounds the
retries. Set `request_timeout_per_mib=0` for a flat `request_timeout`; a
larger `request_timeout` raises the floor for every request. `flush` and
`close` deadlines are unchanged and do not wait for a longer request: one
still in progress at `close` finishes on its own timeout, and its batch is
spooled if a spool is configured.

The cost is that a server which never answers is detected later. A full
batch now holds the single export worker for up to about 3 × 8 s, plus
retry backoff, before it fails, where a flat one-second timeout gave up after
about three seconds. Events captured meanwhile wait in the bounded queue; if
it fills, the excess is recorded as `buffer_overflow` capture gaps. A
`flush(5)` call raises `CaptureIncomplete` at its five-second deadline, long
before that batch has failed.

Gap summaries keep delivered sequences contiguous under queue pressure.
Once a network attempt has an ambiguous result, the server may have accepted
events whose acknowledgement was lost; subsequent gap delivery can conflict
or fail too. **Remote gap persistence cannot be promised when ingest is
unavailable.** Sticky `status.incomplete`, loss/failure counts and
`CaptureIncomplete` from `flush`/`close` are authoritative locally; never
seal such a run as complete. Raw requests and server error bodies are
excluded from SDK errors and warnings.

`flush(timeout)` waits only to its deadline, raises if draining fails, and
raises after historical loss even if gap evidence was delivered.
`close(timeout)` rejects new data, attempts a bounded drain, then interrupts
backoff and stops the worker. Requests in progress finish on their transport
timeouts. Custom transports **must** honor the timeout and raise
`CaptureError` on network failures; Python cannot kill arbitrary blocking
custom code. The built-in transport closes each connection on success/error,
requires HTTPS except loopback HTTP, and never follows redirects.

Misuse/schema failures raise `CaptureError` or `ValueError`. If an agent is
already raising, terminal capture/cleanup failures warn instead of replacing
its exception. `CancelledError` propagates unchanged after terminal failure
capture and context restoration. Cancelling async flush/close does not
cancel its bounded cleanup thread or the exporter; close the client later
if its lifetime continues. Cancelling in-flight run creation cannot undo
server creation: no context activates, but an open server run may remain.

## Optional crash-recovery spool

The exporter holds events in memory, so a process that dies takes its
unexported evidence with it. The spool is the optional answer: a small
on-disk queue that survives the crash and can be drained by the next process.
Events in a batch the server never accepted are spooled, and so is every event
still queued when `close()` returns, so a process exiting during an outage
leaves all of its unexported evidence on disk. A batch still in flight at
`close()` is spooled then, ahead of the queued events, so the spool keeps each
run's events in sequence order and a drain can deliver them. If that request
succeeds after all, the drain re-sends those events and the server
acknowledges them as duplicates. Spooled events still count as
`buffered_events` in `ExportStatus`, because the server has not received them.

`close()` also spools every `capture.gap` marker the server has not
acknowledged, so a drained run still records its loss instead of reading as
complete (#507). In order, `close()` spools: the batch in flight, whether
events or a gap marker; then the queued events, with each pending gap marker
placed where its stream lost the event, ahead of the first queued event of
that stream captured after it (or after the stream's last event); a marker
that merged several drops sits at the first. Each record carries the wire
sequence the exporter would have sent it at, and a marker's `after_sequence`
names the event just before it. A gap marker whose request fails without a
refusal is spooled by the worker rather than dropped; one `close()` already
spooled is not spooled again. If an event batch `close()` already spooled then
fails, the worker spools the marker it records for it, after that stream's
other records, so a drain still records the failure (#518). The worker writes
that marker only if the process lives until it does: if the process exits
while the worker is still waiting, the marker is never written. No event is
lost then, because `close()` had already spooled the whole batch, so a drain
delivers every event and the run is complete. `close()` takes its
records under the exporter lock but writes them outside it, so `status`,
`emit` and fork never wait for spool I/O; the worker's late marker waits until
every `close()` has written them, so it always follows the batch (#520). The
worker takes the marker as it records it, so an overlapping second `close()`
cannot spool it early; while it waits it still counts as pending. Markers
hold no payload from the dropped event, only the stream's identifiers, reason
and count, so they are as redacted as any other record. Spooled markers still
count as `pending_gaps`. `close()` stays bounded by the work it has: spooling
is local, at most one marker per stream is pending, and `close(timeout)` does
not bound the spool writes themselves.

```python
from pathlib import Path

from anvil import AnvilClient, SpoolConfig

client = AnvilClient(
    "http://127.0.0.1:8080/v1",
    api_key="project-capture-write-key",
    project_id=project,
    spool=SpoolConfig(directory=Path("~/.anvil/spool").expanduser()),
)
```

Writing capture evidence to disk is a privacy decision, not a reliability
one, so it is **off unless asked for** — there is no default directory — and
it is constrained in four ways.

**Only redacted events are written.** Every payload that has been through the
redaction policy carries a `redactions` list and a `replay_safe` flag; a
record without them is refused. The check is structural, so a raw payload
cannot reach the disk even by mistake.

**The spool is private.** The directory is `0o700` and records are `0o600`. A
directory that is a symlink, is not a directory, or is accessible to other
users is refused rather than tightened: something else created it, and
silently taking it over is how one process writes its evidence into
another's.

**It is bounded.** Records, bytes and individual record size are capped, and a
full spool refuses new records rather than evicting old ones. A spool that
evicts is a spool that decides which evidence to lose. A refusal is counted
and reported through `SpoolStatus.incomplete`.

**It expires.** A record older than `max_age_seconds` (a day by default) is
deleted unread. Capture evidence nobody recovered is not worth keeping on a
laptop indefinitely.

### Corruption

Corruption is expected, because the interesting case is a process killed
mid-write. Each record is one line carrying the SHA-256 of its own event
bytes, so a truncated tail, a missing newline, a tampered field or a record
from another spool version all fail and the record is dropped. A corrupt
record is counted and deleted; it is never yielded, never retried and never
quoted in an error message, because the bytes that failed to parse are
exactly the bytes nobody has validated. One corrupt record does not hide the
intact ones around it.

### Errors, cancellation and cleanup

Writes go to a temporary file, are `fsync`-ed and renamed into place, so a
crash leaves either a complete record or a `.partial` file that recovery
deletes. `Spool.drain(transport, project_id=...)` re-sends recovered records
in batches grouped per run and stream, of at most `max_batch` events (default
100). The server refuses a batch whose events carry more than one `stream_id`,
as the exporter's batches never do, so the drain starts a new batch whenever
`(run_id, stream_id)` changes and sends records in the order they were
spooled. Each serialized
request body is at most 4 MiB, including the JSON envelope and separators.
Each batch request gets the exporter's scaled timeout,
`max(timeout, timeout_per_mib * MiB)` of its body: `timeout` (default five
seconds) is the floor and `timeout_per_mib` defaults to two seconds per MiB,
so a batch up to 2.5 MiB keeps five seconds and a full 4 MiB batch gets eight.
Recovery usually follows an outage, when the server is busiest, and a flat
five seconds could expire before a full batch was answered, leaving it
spooled. Pass `timeout_per_mib=0` for a flat `timeout`; a negative or
non-finite rate raises `ValueError` before any request.
The drain deletes each record only after the server acknowledges it, so a crash mid-drain
re-sends rather than loses — the idempotency key makes that safe.

When the drain is given `project_id`, a batch the server rejects for its
content (`400`, `409` or `422`) cannot succeed on any later attempt. The drain
deletes it, counts its records in `SpoolStatus.rejected` (which makes
`SpoolStatus.incomplete` true) and moves on, so one bad run or stream cannot
block the others: records of a stream the server does not know are rejected
without taking another stream's records with them. Any other failure, such as a network error, `401`, `403`, `404`, `413`,
`429` or a `5xx`, stops the drain and leaves everything it has not confirmed.
`404` is not a rejection because a wrong base URL or proxy answers it for every
batch. A drain without `project_id` never deletes a record on a rejection: the
server answers `400` to every such batch, whatever it holds, so the drain stops
and keeps the records for a retry with the right `project_id`. A `project_id`
that is not a canonical UUIDv7 raises `ValueError` before any request, since the
server answers `400` to it whatever the batch holds.

The server stores a stream's events only at consecutive sequences. An event
is spooled with the sequence the server refused it at, so after an outage
several records can share one number. An event spooled by `close()` that was
never sent carries the sequence the exporter would have sent it at next, so a
stream's lowest spooled number is where the server's copy of it ends. Before sending, the drain numbers each
stream's records on from the lowest one, in the order they were spooled, and
writes the new numbers back to the records (keeping their age). A
`capture.gap` record whose `after_sequence` named the event just before it
is moved with it, so it still does. A drain that
fails or crashes then re-sends identical events, which the server counts as
duplicates. This fits the stream as the failed process left it; if that
process later stored more events on the stream, the drain is refused and the
records stay until they expire.

A spool failure never becomes a capture failure: the exporter's hand-off is
best effort, because the event is already lost from the server's point of
view and raising there would replace a recorded gap with an exception.
Spooling an event does **not** remove its `capture.gap`: the server has not
accepted it, and may never be given it. A gap marker that never reached the
server is spooled too, so a drained run reports the loss even when the drain
delivers the events.

A gap is never resolved, not even when a drain delivers every lost event: the
run keeps its `capture.gap` and seals `sealed_incomplete`. Instead, every drain
batch reports itself with `delivery=spool`, and the server's
`GET /runs/{run_id}/capture-gaps` shows, next to each gap's `expected_count`,
`recovery_evidence_events`: how many events of the gap's stream a spool drain
stored. That is evidence of recovery, not proof. The drain renumbers, so the
server cannot tell which events were the lost ones, and the count includes
events spooled for other reasons, such as ones still queued at `close()`. The
count is per stream, not per gap: every gap of a stream reports the same total,
so two outages on one stream share it and it must be weighed against both
losses together. An
SDK that predates this reports nothing, so its drains count zero (#514).

## Compatibility, packaging and verification

The distribution name (`anvil-schema`, at 1.1.0 since it gained the recording modules) and SDK
`anvil.__version__` (0.1.0) are preserved; the previously unshipped `anvil`
namespace is now included. Python 3.10 remains the minimum supported interpreter.
REST `/v1` and event `schema_version="1"` are unchanged. Other constructor
schema versions fail explicitly rather than downgrading. Unknown additive
response fields are ignored; unknown event types/versions fail closed.

`uv build sdk/python --out-dir sdk/python/dist` builds an sdist and a wheel
from it. Build hooks copy all eight authoritative `schemas/v1` documents
into package resources, so installed validation needs no source checkout.
Source installations use authoritative repository schemas.
`requirements.lock` records the direct pinned validator dependency, not a
transitive resolver lock.

`anvil_schema.canonical` is Anvil's one RFC 8785 canonical JSON
implementation, standard library only. The server re-exports it as
`anvil_server.canonical`. `tool_schema_digest(input_schema)` is the
`arguments_schema_digest` of an MCP tool: the lowercase hex SHA-256 of the
canonical form of its `inputSchema` object. Capture adapters record it on
`tool.requested`, and the MCP fixture server matches a replayed call against
it (`docs/recorded-reexecution.md`). It raises `TypeError` for anything but an
object and `CanonicalizationError` for a schema with no canonical form
(non-finite or out-of-range numbers, non-string keys, unpaired surrogates,
cycles).

```sh
uv venv sdk/python/.venv --python 3.12
uv pip install --python sdk/python/.venv/bin/python -e './sdk/python[test]'
sdk/python/.venv/bin/python -m pytest sdk/python/tests -q
```

Tests cover nested contexts, mutable inputs, exceptions, async cancellation,
rejected schemas, canaries in streams/errors, queue/byte pressure, oversized
events, retries, Retry-After, idempotency, invalid acknowledgements, explicit
gaps, cleanup deadlines and loopback HTTP without production credentials.
`server/tests/test_postgres_capture.py` uploads a conformance fixture through
the real exporter to the real API over PostgreSQL and reads the same event
identities back through the events API.

CI runs the SDK tests on Python 3.11, 3.12 and 3.13. OTLP ingestion or export
and release publication are **not implemented** here. The opt-in
crash-recovery spool is described in
[Optional crash-recovery spool](#optional-crash-recovery-spool).

## OpenTelemetry correlation

`anvil.otel.map_span(span)` maps one finished OpenTelemetry span to its
trace, span and parent-span identifiers, its name and the
`gen_ai.operation.name` and `gen_ai.system` attributes. It accepts:

- an `opentelemetry-sdk` `ReadableSpan`, or any object with
  `get_span_context()`, `parent`, `name` and `attributes`, using integer ids;
- the dictionary from `ReadableSpan.to_json()`, with `0x`-prefixed ids and
  `parent_id`;
- a dictionary with bare hexadecimal `trace_id`/`span_id` at the top level
  or under `context`, and `parent_span_id` or `parent.span_id`.

Output ids are always lowercase hexadecimal without a prefix: 32 characters
for the trace and 16 for spans. Every record is `replay_safe: false` and
`replay_eligibility: ineligible`, because traces alone cannot supply
deterministic model/tool fixtures.

The SDK does not depend on OpenTelemetry, and `anvil.otel` never imports
it. To map spans as they finish, register a span processor whose `on_end`
calls `map_span(span)`. The mapper only reads the span, so other processors
and exporters on the same `TracerProvider` see the same spans unchanged.
`sdk/python/tests/test_otel_sdk.py` proves this against a real
`opentelemetry-sdk` pipeline beside an in-memory exporter.

Errors. A malformed identity raises `ValueError`. That covers non-hex or
wrong-length ids, non-integer ids from a span object, and the all-zero
trace or span id, which W3C Trace Context defines as invalid. A non-mapping
`context`, `parent` or `attributes` also raises `ValueError`, as does an
object with no `get_span_context()`. Nothing is partially returned. The SDK
`TracerProvider` catches and logs an exception raised in a processor's
`on_end`, so a rejected span does not stop other processors. Catch the
error yourself if you need to count or report rejections.

Cancellation and cleanup. Mapping is a synchronous, pure function. It holds
no resources, starts no threads and performs no I/O, so there is nothing to
cancel or close. Shutting down the `TracerProvider` is the application's
responsibility, as before.

The supported surface is span-level mapping of `ReadableSpan` objects and
their exported dictionaries. Anvil does not receive OTLP, run an OTLP
exporter or install a tracer. OTLP ingestion is out of scope.
