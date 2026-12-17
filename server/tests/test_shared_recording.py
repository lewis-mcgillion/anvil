"""The recording code the server shares with local recorders (``anvil_schema.recording``).

A recorder that seals a run without a server (the Claude Code plugin's local
mode) cannot import this package, so the pure parts of sealing live in
``anvil_schema``: the server's mandatory capture policy, the seal, the
per-event summary and content hash, and the archive writer. These tests pin
that the server uses the same functions, and that the shared renderings of an
event equal what the server's own ``Event`` model and ``stored_event`` give.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import UUID

import pytest

import anvil_schema.capture_policy
import anvil_schema.recording as recording
import anvil_schema.sealing
from anvil_server import bundles, events, policy, sealing
from anvil_server.bundles import validate_recording_archive, verify_importable_recording
from anvil_server.events import Event, apply_policy, event_hash, stored_event
from anvil_server.identifiers import new_uuid7

PROJECT = "0199b167-0000-7000-8000-0000000000c1"


def test_the_server_uses_the_shared_policy_seal_and_archive_writer():
    assert policy.enforce is anvil_schema.capture_policy.enforce
    assert policy.MARKER == anvil_schema.capture_policy.MARKER
    assert policy.PolicyError is anvil_schema.capture_policy.PolicyError
    assert sealing.seal is anvil_schema.sealing.seal
    assert sealing.IncompleteCapture is anvil_schema.sealing.IncompleteCapture
    assert bundles.export_bundle is recording.export_bundle
    assert bundles.MAX_BUNDLE == recording.MAX_BUNDLE and bundles.MAX_ARTIFACT == recording.MAX_ARTIFACT
    assert events.require_storable is recording.require_storable


def wire_event(occurred_at: str, **fields) -> dict:
    """An event as the SDK puts it on the wire."""
    run, stream = str(new_uuid7()), str(new_uuid7())
    event = {"schema_version": "1", "event_id": str(new_uuid7()), "run_id": run, "stream_id": stream,
             "sequence": 3, "type": "tool.completed", "occurred_at": occurred_at,
             "trace_id": "0" * 31 + "1", "span_id": "a" * 16,
             "parent_event_ids": [str(new_uuid7())], "invocation_id": str(new_uuid7()),
             "payload": {"tool_name": "Bash", "result": {"stdout": "x", "n": 1.0, "none": None},
                         "replay_safe": False}}
    return event | fields


SHAPES = [
    wire_event("2026-12-17T14:36:55.123Z"),
    wire_event("2026-12-17T14:36:55.000Z"),
    wire_event("2026-12-17T14:36:55.100000+00:00"),
    wire_event("2026-12-17T14:36:55.123456+02:00"),
    wire_event("2026-12-17T14:36:55.999Z", trace_id=None, span_id=None, invocation_id=None,
               parent_event_ids=[]),
    wire_event("2026-12-17T14:36:55.001Z", replay_safe=True,
               payload={"text": "Authorization: Bearer abcdefghijklmnop", "replay_safe": True}),
]


def row(event: Event) -> dict:
    """A stored event row, as PostgreSQL returns it (times in UTC)."""
    return {"event_id": event.event_id, "run_id": event.run_id, "stream_id": event.stream_id,
            "sequence": event.sequence, "schema_version": event.schema_version, "event_type": event.type,
            "occurred_at": event.occurred_at.astimezone(timezone.utc), "trace_id": event.trace_id,
            "span_id": event.span_id, "parent_event_ids": [str(p) for p in event.parent_event_ids],
            "invocation_id": event.invocation_id, "payload": event.payload, "replay_safe": event.replay_safe}


@pytest.mark.parametrize("wire", SHAPES)
def test_the_shared_event_rendering_is_the_server_models(wire):
    model = Event.model_validate(json.loads(json.dumps(wire)))
    document = recording.event_document(json.loads(json.dumps(wire)))
    assert document == model.model_dump(mode="json", exclude_none=True)
    assert recording.content_hash(document) == event_hash(model)


@pytest.mark.parametrize("wire", SHAPES)
def test_the_shared_policy_step_is_the_servers(wire):
    [enforced] = apply_policy([Event.model_validate(wire)])
    document = recording.enforce_event(recording.event_document(wire))
    assert document == enforced.model_dump(mode="json", exclude_none=True)
    assert recording.content_hash(document) == event_hash(enforced)


@pytest.mark.parametrize("wire", SHAPES)
def test_the_shared_stored_rendering_is_the_servers(wire):
    model = Event.model_validate(wire)
    stored = recording.stored_document(recording.event_document(wire))
    assert stored == stored_event(row(model))
    # The seal reads stored rows back through the model, in UTC.
    again = Event.model_validate(stored_event(row(model)))
    assert recording.event_document(stored) == again.model_dump(mode="json", exclude_none=True)


def test_the_shared_summary_is_the_servers():
    models = [Event.model_validate(wire) for wire in SHAPES]
    documents = [recording.event_document(wire) for wire in SHAPES]
    for version in ("1", "2"):
        assert recording.sealed_summary(documents, version) == bundles.sealed_summary(models, version)


def test_the_event_rendering_refuses_invalid_events():
    good = SHAPES[0]
    for bad in (good | {"event_id": "not-a-uuid"},
                good | {"run_id": "0199b167-0000-4000-8000-0000000000c1"},
                good | {"sequence": -1}, good | {"sequence": True},
                good | {"type": "tool.exploded"}, good | {"occurred_at": "yesterday"},
                good | {"occurred_at": "2026-12-17T14:36:55"},
                good | {"payload": {"text": "nul\x00"}}, good | {"payload": {"n": float("nan")}},
                good | {"extra": 1}, good | {"replay_safe": "yes"}, good | {"schema_version": "2"}):
        with pytest.raises(ValueError):
            recording.event_document(bad)


def test_a_run_sealed_by_the_shared_code_verifies_as_an_importable_archive():
    run, stream = str(new_uuid7()), str(new_uuid7())
    wires = [wire_event("2026-12-17T14:36:55.123Z", run_id=run, stream_id=stream, sequence=index,
                        parent_event_ids=[],
                        type=kind, payload=payload)
             for index, (kind, payload) in enumerate([
                 ("run.started", {"agent_name": "a", "adapter": "x", "adapter_version": "1"}),
                 ("message.created", {"role": "user", "content": "token=abcdefghijk"}),
                 ("run.completed", {"outcome": "succeeded"})])]
    stored = [recording.stored_document(recording.enforce_event(recording.event_document(w)))
              for w in wires]
    summary = recording.sealed_summary([recording.event_document(event) for event in stored], "2")
    manifest = recording.seal_recording(run, PROJECT, summary, [stream], acknowledge_incomplete=False)
    archive = recording.recording_archive(str(new_uuid7()), run, manifest, stored)
    checked, models, artifacts = verify_importable_recording(archive)
    assert checked["manifest"] == manifest and artifacts == {}
    assert checked["manifest_sha256"] == recording.manifest_sha256(manifest)
    assert [event_hash(model).hex() for model in models] == [
        recording.content_hash(recording.event_document(event)).hex() for event in stored]
    assert manifest["capture_completeness"] == "sealed_complete"
    assert manifest["artifacts"] == [] and manifest["schema_version"] == "2"
    assert validate_recording_archive(archive)[0]["events"] == stored
    assert UUID(manifest["run_id"]) == UUID(run)
