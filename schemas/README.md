# Anvil event and recording schemas

This directory contains the frozen, versioned JSON Schemas for Anvil's event and
recording contract, as required by `docs/architecture.md` ("Storage and
versioning", "Replay, comparison and fault design"). Two validators read the
`v1/` documents: the Python package `anvil_schema` (`sdk/python/anvil_schema`)
and the TypeScript package `@anvil/schemas` (`web/schemas`). The shared fixture
corpus in `fixtures/schema/v1/` proves the two agree on positive and negative
cases. No validator loads `v2/`.

## Layout

Every schema under `v1/` is JSON Schema draft 2020-12 and carries a stable
`$id` under `https://anvil.dev/schemas/v1/`:

| Schema | Covers |
|---|---|
| `defs.schema.json` | Shared scalars: `schema_version`, UUIDv7, OTel trace/span IDs, timestamps, SHA-256, JSON Pointers, event types, completeness/outcome enums |
| `event.schema.json` | The immutable event envelope and per-type payloads (`run.started` … `fault.applied`) |
| `run.schema.json` | Run metadata; capture completeness is separate from execution outcome |
| `stream.schema.json` | Per-stream ordering metadata (sequences are per stream, never a global order) |
| `artifact.schema.json` | Bounded, SHA-256-hashed artifact metadata |
| `capture-gap.schema.json` | Explicit capture-gap records — failed capture reports gaps, never silently succeeds |
| `seal.schema.json` | Seal request; `acknowledge_incomplete` gates sealing runs with known gaps |
| `manifest.schema.json` | Immutable recording manifest, including re-execution provenance (image digest, adapter, fixtures, model mode, fault plan, budgets) |
| `../v2/manifest.schema.json` | Recording manifest version 2: same shape, but `payload_sha256` also attests each event's content hash |

Tool policies are versioned separately: `policy/v1/policy.schema.json`
(`$id` `https://anvil.dev/schemas/policy/v1/policy.json`) defines the allow,
ask and deny rules of `docs/policy-rules.md`, with fixtures in
`fixtures/policy/v1/`.

## Versioning and compatibility

- `schema_version` is pinned to `"1"` everywhere except recording manifests.
  Any other value MUST be rejected with an explicit validation error;
  validators must never guess.
- Recording manifests: new seals write `schema_version: "2"`, whose
  `payload_sha256` covers each event's content hash. Version 1 manifests
  attest event metadata only; they stay valid under `v1/manifest.schema.json`
  and the server verifies each archive under the version its manifest
  declares, never reinterpreting one as the other.
- Schemas are **closed**: `additionalProperties: false` on every defined
  object, and the event-type and state enums are exhaustive. Unknown fields and
  unknown event types fail validation rather than being silently dropped.
- Evolution rules (per `docs/architecture.md`: "Schema evolution requires
  explicit compatibility and migrations"):
  - Additive, optional-only changes may remain in `v1` but require updating
    `fixtures/schema/v1/` and this document in the same change.
  - Any breaking change (removed/renamed field, tightened constraint, new
    required field, new enum semantics) requires a new `schemas/v2/` directory,
    a new `schema_version` value and a documented migration path.
  - A baseline update creates a new immutable recording; existing recordings
    and their manifests are never overwritten.
- Size limits (event 256 KiB, ingest batch 4 MiB / 500 events, artifact 8 MiB,
  run 64 MiB) are enforced by the ingest path, not by these schemas; the
  schemas document the shapes only.

## Replay safety invariant

These schemas only *describe* captured data. Recorded playback projects stored
events under this pinned schema version and never executes agent code, model
calls or original tools. The `manifest.schema.json` re-execution provenance
records fixture policy (`strict`), model mode and budgets so that re-execution
evidence is auditable; nothing in this contract permits a replay path to invoke
production tools.

## Consumption

- **Python**: `anvil_schema.validate(schema, data)` (distribution
  `anvil-schema`, `sdk/python`) validates with `jsonschema`'s draft 2020-12
  validator, with format checking on, and raises
  `anvil_schema.ValidationError`. It reads the copies that
  `sdk/python/_build.py` puts into wheels and sdists, or `schemas/v1/` in a
  checkout. The capture SDK (`sdk/python/anvil/_client.py`) checks each event
  against `event` and raises `CaptureError` on failure; the server's
  divergence comparison (`server/anvil_server/divergence/comparison.py`)
  validates every recording event against `event`.
- **TypeScript**: `validate(schema, data)` in `web/schemas/src/index.ts`
  reads every `*.schema.json` in `schemas/v1/` on first use and compiles them
  with Ajv's draft 2020-12 build (`strict: true`) plus `ajv-formats`. It throws
  `ValidationError`.
- **Server ingest** does not load these files. `server/anvil_server/events.py`
  checks the event envelope with a Pydantic model (`extra="forbid"`,
  `schema_version` `^1$`, the event-type enum, UUIDv7 `event_id`, `run_id`,
  `stream_id` and `invocation_id`). It parses `parent_event_ids` as UUIDs
  but does not check their version, although `event` requires UUIDv7.

Both validators accept the seven names `event`, `run`, `stream`, `artifact`,
`seal`, `capture-gap` and `manifest`; `defs` is reference-only. Each suite
asserts that list matches the `v1/` documents on disk.

## Validation errors

Each validator raises or throws an explicit `ValidationError` whose message
names the schema and version (`anvil schema <name> v1: validation failed: ...`)
and the failing instance location. Malformed JSON and unknown schema names are
`ValidationError`s too. Fixtures ending in `.invalid.json` are the negative
contract and must fail in both validators: `sdk/python/tests/test_schema.py`
and `web/schemas/test/schema.test.ts` iterate the same corpus, and the
`Schema contract` workflow runs both. Resource cleanup is trivial by design:
validation is pure and in-memory, and compiled schemas are immutable and safe
to cache and share.
