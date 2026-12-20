"""Atomic immutable event ingest into the canonical PostgreSQL schema."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from anvil_schema.recording import content_hash, enforced, require_storable

from .database import project_connection
from .quota import CaptureLimits, charge_open_bytes, claim_in_flight_slot

MAX_BATCH_EVENTS = 500
MAX_BATCH_BYTES = 4 * 1024 * 1024
MAX_EVENT_BYTES = 256 * 1024
MAX_RUN_BYTES = 64 * 1024 * 1024

EVENT_TYPES = frozenset({
    "run.started", "run.completed", "run.failed", "message.created",
    "model.requested", "model.chunk", "model.completed", "model.failed",
    "tool.requested", "tool.completed", "tool.failed", "state.checkpoint",
    "capture.gap", "fault.applied",
})


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str = Field(pattern="^1$")
    event_id: UUID
    run_id: UUID
    stream_id: UUID
    sequence: int = Field(ge=0)
    type: str = Field(pattern=r"^(run\.(started|completed|failed)|message\.created|model\.(requested|chunk|completed|failed)|tool\.(requested|completed|failed)|state\.checkpoint|capture\.gap|fault\.applied)$")
    occurred_at: datetime
    trace_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    span_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")
    parent_event_ids: list[UUID] = Field(default_factory=list)
    invocation_id: UUID | None = None
    payload: dict
    replay_safe: bool = False

    @field_validator("event_id", "run_id", "stream_id", "invocation_id")
    @classmethod
    def require_uuidv7(cls, identifier):
        if identifier is not None and identifier.version != 7:
            raise ValueError("Expected UUIDv7")
        return identifier

    @field_validator("payload")
    @classmethod
    def require_storable_payload(cls, payload):
        require_storable(payload)
        return payload


class Conflict(ValueError):
    pass


def is_unique_violation(error: IntegrityError) -> bool:
    """Whether an insert collided with an existing key.

    Identifiers are global, but row-level security hides other projects'
    rows from the lookups that precede an insert. A collision with an
    invisible row therefore surfaces only as this violation, and is answered
    as the same conflict a visible one gets.
    """
    return getattr(error.orig, "sqlstate", None) == "23505"


class RunNotFound(ValueError):
    pass


class PayloadTooLarge(ValueError):
    pass


def event_hash(event: Event) -> bytes:
    """The event's content hash (``anvil_schema.recording.content_hash``)."""
    return content_hash(event.model_dump(mode="json", exclude_none=True))


def stored_event(row) -> dict:
    """Render a stored event row exactly as reads and recording archives expose it."""
    return {"event_id": str(row["event_id"]), "run_id": str(row["run_id"]),
            "stream_id": str(row["stream_id"]), "sequence": row["sequence"],
            "schema_version": row["schema_version"], "type": row["event_type"],
            "occurred_at": row["occurred_at"].isoformat(), "trace_id": row["trace_id"],
            "span_id": row["span_id"], "parent_event_ids": row["parent_event_ids"],
            "invocation_id": str(row["invocation_id"]) if row["invocation_id"] else None,
            "payload": row["payload"], "replay_safe": row["replay_safe"]}


def event_resource(row) -> dict:
    """Render a stored event row as the published `Event` resource.

    Unlike `stored_event`, which archives and seal hashes depend on, absent
    optional fields are omitted rather than null, the storage-only
    `replay_safe` column is left out (the payload carries its own flag), and
    `occurred_at` is UTC with millisecond precision.
    """
    occurred = row["occurred_at"].astimezone(timezone.utc)
    resource = {"schema_version": row["schema_version"], "event_id": str(row["event_id"]),
                "run_id": str(row["run_id"]), "stream_id": str(row["stream_id"]),
                "sequence": row["sequence"], "type": row["event_type"],
                "occurred_at": occurred.strftime("%Y-%m-%dT%H:%M:%S.") + f"{occurred.microsecond // 1000:03d}Z",
                "parent_event_ids": row["parent_event_ids"],
                "payload": row["payload"]}
    for field in ("trace_id", "span_id", "invocation_id"):
        if row[field] is not None:
            resource[field] = str(row[field])
    return resource


def capture_gap_resource(row) -> dict:
    """Render a stored ``capture.gap`` with the spool delivery evidence beside it (#514).

    ``recovery_evidence_events`` counts the events of the gap's stream, other
    than gap markers, stored from batches their uploader reported as a spool
    drain. It is evidence that lost events may have been recovered, never
    proof: a drain renumbers, so nothing says which events were the lost
    ones, and the count includes events spooled for other reasons. It never
    resolves the gap or changes how the run seals. Payload fields that are
    missing or of the wrong type are reported as ``None``, never guessed.
    """
    payload = row["payload"] if isinstance(row["payload"], dict) else {}

    def integer(name):
        value = payload.get(name)
        return value if type(value) is int else None

    reason = payload.get("reason")
    return {"event_id": str(row["event_id"]), "stream_id": str(row["stream_id"]),
            "sequence": row["sequence"], "reason": reason if isinstance(reason, str) else None,
            "after_sequence": integer("after_sequence"), "expected_count": integer("expected_count"),
            "recovery_evidence_events": row["recovery_evidence_events"] or 0}


def validate_batch(run_id: UUID, stream_id: UUID, events: list[Event]) -> None:
    if not events or len(events) > MAX_BATCH_EVENTS:
        raise ValueError("Invalid batch size")
    ids = set()
    total = 0
    for event in events:
        if event.run_id != run_id or event.stream_id != stream_id or event.event_id in ids:
            raise Conflict("Event identity or stream mismatch")
        ids.add(event.event_id)
        size = len(event.model_dump_json().encode())
        total += size
        if size > MAX_EVENT_BYTES or total > MAX_BATCH_BYTES:
            raise PayloadTooLarge("Event payload exceeds ingest limit")


def apply_policy(events: list[Event]) -> list[Event]:
    """Return events with the mandatory capture policy applied.

    Every write path goes through here, so no caller can store a payload the
    policy has not seen. Redaction happens before the content hash, so a
    recording's identity attests to what was actually stored rather than to
    bytes the server deliberately discarded.
    """
    result = []
    for event in events:
        # Shared with recorders that seal without a server (anvil_schema.recording).
        payload, replay_safe = enforced(event.type, event.payload, event.replay_safe)
        result.append(event.model_copy(update={"payload": payload, "replay_safe": replay_safe}))
    return result


async def accept_batch(engine: AsyncEngine, project_id: UUID, run_id: UUID,
                       stream_id: UUID, events: list[Event],
                       limits: CaptureLimits | None = None, from_spool: bool = False) -> dict[str, int]:
    """Store a batch atomically; ``from_spool`` is the uploader's report that it is a spool drain.

    That report is stored beside each new event as recovery evidence only
    (#514). It is not part of the event, its hash or any seal input, so it
    cannot change what a run seals as; any client with ``capture:write`` can
    set it. A duplicate keeps the delivery it was first stored with.
    """
    # Limits first: the policy scans every string, so an oversized batch must be
    # refused before it can spend CPU on the event loop. Checked again after,
    # because redacting a credential-named field can grow the payload.
    validate_batch(run_id, stream_id, events)
    events = apply_policy(events)
    validate_batch(run_id, stream_id, events)
    accepted = duplicates = charged = 0
    async with project_connection(engine, project_id) as connection:
        if limits is not None:
            await claim_in_flight_slot(connection, project_id, limits)
        run = (await connection.execute(text("""
            SELECT capture_status, capture_bytes FROM runs
            WHERE id = :run AND project_id = :project FOR UPDATE
        """), {"run": run_id, "project": project_id})).first()
        if run is None:
            raise RunNotFound("Run not found")
        if run.capture_status != "open":
            raise Conflict("Run is sealed or unavailable")
        row = (await connection.execute(text("""
            SELECT next_sequence FROM run_streams
            WHERE project_id = :project AND run_id = :run AND id = :stream FOR UPDATE
        """), {"project": project_id, "run": run_id, "stream": stream_id})).first()
        if row is None:
            raise ValueError("Unknown or inaccessible stream")
        # Every stored event and artifact is charged to capture_bytes, so the run's
        # size is read, not re-measured over all of its events on every batch.
        current_bytes = run.capture_bytes
        stored = dict((await connection.execute(text("""
            SELECT event_id, content_hash FROM events
            WHERE project_id = :project AND event_id = ANY(:events)
        """), {"project": project_id, "events": [event.event_id for event in events]})).all())
        sequence = row.next_sequence
        new = []
        for event in events:
            digest = event_hash(event)
            if event.event_id in stored:
                if stored[event.event_id] != digest:
                    raise Conflict("Event identity reused with different contents")
                duplicates += 1
                continue
            if event.sequence != sequence:
                raise Conflict("Sequence mismatch")
            size = len(json.dumps(event.payload, separators=(",", ":")).encode())
            if current_bytes + size > MAX_RUN_BYTES:
                raise PayloadTooLarge("Run storage limit exceeded")
            new.append((event, digest))
            sequence += 1
            accepted += 1
            charged += size
            current_bytes += size
        if new:
            try:
                await connection.execute(text("""
                    INSERT INTO events (event_id, project_id, run_id, stream_id, sequence,
                      schema_version, event_type, occurred_at, trace_id, span_id,
                      parent_event_ids, invocation_id, payload, content_hash, replay_safe,
                      delivered_from_spool)
                    SELECT event_id, :project, :run, :stream, sequence, '1', event_type,
                      occurred_at, trace_id, span_id, parent_event_ids, invocation_id,
                      payload, content_hash, replay_safe, :from_spool
                    FROM unnest(CAST(:ids AS uuid[]), CAST(:sequences AS bigint[]),
                      CAST(:types AS text[]), CAST(:occurred AS timestamptz[]),
                      CAST(:traces AS text[]), CAST(:spans AS text[]), CAST(:parents AS jsonb[]),
                      CAST(:invocations AS uuid[]), CAST(:payloads AS jsonb[]),
                      CAST(:hashes AS bytea[]), CAST(:replay_safe AS boolean[]))
                      AS batch(event_id, sequence, event_type, occurred_at, trace_id, span_id,
                        parent_event_ids, invocation_id, payload, content_hash, replay_safe)
                """), {"project": project_id, "run": run_id, "stream": stream_id,
                       "ids": [event.event_id for event, _ in new],
                       "sequences": [event.sequence for event, _ in new],
                       "types": [event.type for event, _ in new],
                       "occurred": [event.occurred_at for event, _ in new],
                       "traces": [event.trace_id for event, _ in new],
                       "spans": [event.span_id for event, _ in new],
                       "parents": [json.dumps([str(item) for item in event.parent_event_ids]) for event, _ in new],
                       "invocations": [event.invocation_id for event, _ in new],
                       "payloads": [json.dumps(event.payload) for event, _ in new],
                       "hashes": [digest for _, digest in new],
                       "replay_safe": [event.replay_safe for event, _ in new],
                       "from_spool": from_spool})
            except IntegrityError as error:
                if is_unique_violation(error):
                    raise Conflict("Event identity already exists") from None
                raise
        await charge_open_bytes(connection, project_id, run_id, charged, limits)
        if accepted:
            await connection.execute(text("""
                UPDATE run_streams SET next_sequence = :sequence
                WHERE project_id = :project AND id = :stream
            """), {"sequence": sequence, "project": project_id, "stream": stream_id})
    return {"accepted": accepted, "duplicates": duplicates}
