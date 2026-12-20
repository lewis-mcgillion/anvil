from datetime import datetime, timezone
from uuid import UUID

import pytest

from anvil_server.events import (Conflict, Event, MAX_BATCH_EVENTS, MAX_EVENT_BYTES,
                                 apply_policy, event_hash, validate_batch)


RUN = UUID("0199b167-0000-7000-8000-000000000021")
STREAM = UUID("0199b167-0000-7000-8000-000000000031")


def sample(sequence=0):
    return Event(schema_version="1", event_id=UUID("0199b167-0000-7000-8000-000000000041"),
                 run_id=RUN, stream_id=STREAM, sequence=sequence, type="message.created",
                 occurred_at=datetime.now(timezone.utc), payload={"a": 1, "b": 2})


def test_event_hash_canonicalizes_dict_keys():
    first = sample()
    second = first.model_copy(update={"payload": {"b": 2, "a": 1}})
    assert event_hash(first) == event_hash(second)


def test_batch_duplicate_rejected():
    event = sample()
    with pytest.raises(Conflict):
        validate_batch(RUN, STREAM, [event, event])


def test_batch_wrong_stream_rejected():
    with pytest.raises(Conflict):
        validate_batch(RUN, UUID("0199b167-0000-7000-8000-000000000032"), [sample()])


def test_batch_size_limits_reject_before_database_access():
    with pytest.raises(ValueError, match="batch size"):
        validate_batch(RUN, STREAM, [])
    with pytest.raises(ValueError, match="batch size"):
        validate_batch(RUN, STREAM, [sample()] * (MAX_BATCH_EVENTS + 1))


def test_single_oversized_event_rejected_before_database_access():
    oversized = sample().model_copy(update={"payload": {"text": "x" * MAX_EVENT_BYTES}})
    with pytest.raises(ValueError, match="ingest limit"):
        validate_batch(RUN, STREAM, [oversized])


# Assembled so the repository secret scan does not flag a fake header.
HEADER = "-----BEGIN " + "PRIVATE KEY-----"


def test_size_limits_are_checked_before_the_capture_policy(monkeypatch):
    # The policy scans every string; running it on an oversized event lets one
    # request burn CPU on the event loop before it is rejected anyway.
    import asyncio

    from anvil_server import events as events_module

    def policy_must_not_run(_events):
        raise AssertionError("capture policy ran before the size limits")

    monkeypatch.setattr(events_module, "apply_policy", policy_must_not_run)
    content = HEADER * (300 * 1024 // len(HEADER) + 1)
    oversized = sample().model_copy(update={"payload": {"role": "user", "content": content}})
    # No engine: an oversized batch must be refused before any database access,
    # so a run that does not exist still answers 413 rather than 404.
    with pytest.raises(events_module.PayloadTooLarge):
        asyncio.run(events_module.accept_batch(None, RUN, RUN, STREAM, [oversized]))


@pytest.mark.parametrize("payload", [
    {"a": "x\x00y"},
    {"a\x00": 1},
    {"a": ["ok", {"b": "x\x00"}]},
    {"nested": {"k\x00ey": "v"}},
    {"a": float("nan")},
    {"a": float("inf")},
    {"a": float("-inf")},
    {"a": [1, {"b": float("inf")}]},
])
def test_event_rejects_values_postgres_jsonb_cannot_store(payload):
    # A NUL or a non-finite number can never be stored as jsonb, so it must be
    # refused as invalid input rather than crash the insert with a 500.
    with pytest.raises(ValueError):
        Event.model_validate({**sample().model_dump(), "payload": payload})


def test_event_accepts_other_control_characters_and_large_finite_numbers():
    event = Event.model_validate({**sample().model_dump(), "payload": {"a": "x\x01y", "b": 1.5e308}})
    assert event.payload == {"a": "x\x01y", "b": 1.5e308}


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_raw_non_finite_number_is_400_before_any_database_access(literal):
    import json

    from fastapi.testclient import TestClient

    from anvil_server.app import app

    event = {**sample().model_dump(mode="json"), "payload": {"a": "PLACEHOLDER"}}
    body = json.dumps({"events": [event]}).replace('"PLACEHOLDER"', literal)
    response = TestClient(app).post(f"/v1/projects/{UUID(int=1)}/runs/{RUN}/events:batch",
                                    content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 400, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    assert response.json()["code"] == "invalid_request"


@pytest.mark.parametrize(("sqlstate", "unique"), [("23505", True), ("23514", False),
                                                  ("23503", False), (None, False)])
def test_only_a_unique_violation_counts_as_an_identity_collision(sqlstate, unique):
    from types import SimpleNamespace
    from sqlalchemy.exc import IntegrityError
    from anvil_server.events import is_unique_violation
    original = SimpleNamespace() if sqlstate is None else SimpleNamespace(sqlstate=sqlstate)
    assert is_unique_violation(IntegrityError("INSERT", {}, original)) is unique


def _flagged(payload, **top):
    return sample().model_copy(update={"payload": payload, **top})


@pytest.mark.parametrize(("payload", "top", "expected"), [
    # The schema and the SDK carry the flag in the payload.
    ({"content": "hi", "replay_safe": True, "redactions": []}, {}, True),
    ({"content": "hi", "replay_safe": False, "redactions": []}, {}, False),
    # A flag present in the payload takes precedence over the legacy field.
    ({"content": "hi", "replay_safe": False}, {"replay_safe": True}, False),
    ({"content": "hi", "replay_safe": True}, {"replay_safe": False}, True),
    # Only a real boolean true grants eligibility.
    ({"content": "hi", "replay_safe": "yes"}, {"replay_safe": True}, False),
    # Legacy: the top-level field is used only when the payload has no flag.
    ({"content": "hi"}, {"replay_safe": True}, True),
    ({"content": "hi"}, {}, False),
    # Server redaction removes eligibility whatever the client declared.
    ({"api_key": "sk-test", "replay_safe": True}, {"replay_safe": True}, False),
    ({"api_key": "sk-test"}, {"replay_safe": True}, False),
])
def test_stored_replay_safe_follows_payload_flag(payload, top, expected):
    [event] = apply_policy([_flagged(payload, **top)])
    assert event.replay_safe is expected


def test_server_redaction_is_recorded_in_payload_and_column():
    [event] = apply_policy([_flagged({"api_key": "sk-test", "replay_safe": True},
                                     replay_safe=True)])
    assert event.payload["redactions"] == ["/api_key"]
    assert event.payload["replay_safe"] is False
    assert event.replay_safe is False


def _gap_row(payload, spooled=3):
    return {"event_id": UUID("0199b167-0000-7000-8000-000000000041"), "stream_id": STREAM,
            "sequence": 7, "payload": payload, "recovery_evidence_events": spooled}


def test_a_capture_gap_resource_reports_spool_delivery_next_to_the_loss():
    from anvil_server.events import capture_gap_resource

    resource = capture_gap_resource(_gap_row(
        {"after_sequence": 6, "reason": "exporter_failure", "expected_count": 2,
         "redactions": [], "replay_safe": False}))
    assert resource == {
        "event_id": "0199b167-0000-7000-8000-000000000041", "stream_id": str(STREAM), "sequence": 7,
        "reason": "exporter_failure", "after_sequence": 6, "expected_count": 2,
        "recovery_evidence_events": 3}


@pytest.mark.parametrize("payload", [
    {}, {"after_sequence": True, "reason": 5, "expected_count": "2"},
    {"after_sequence": 1.5, "reason": None, "expected_count": [2]},
], ids=["missing", "wrong-types", "other-types"])
def test_a_capture_gap_resource_never_guesses_malformed_fields(payload):
    from anvil_server.events import capture_gap_resource

    resource = capture_gap_resource(_gap_row(payload, spooled=None))
    assert (resource["reason"], resource["after_sequence"], resource["expected_count"]) == (None, None, None)
    assert resource["recovery_evidence_events"] == 0
