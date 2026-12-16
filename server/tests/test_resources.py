"""The published Run and Event renderings, without a database."""

from datetime import datetime, timedelta, timezone
from uuid import UUID

from anvil_server.events import event_resource
from anvil_server.repositories import run_resource

RUN = UUID("01900000-0000-7000-8000-000000000001")
PROJECT = UUID("01900000-0000-7000-8000-000000000002")
STREAM = UUID("01900000-0000-7000-8000-000000000003")
EVENT = UUID("01900000-0000-7000-8000-000000000004")
PARENT = UUID("01900000-0000-7000-8000-000000000005")
INVOCATION = UUID("01900000-0000-7000-8000-000000000006")
CREATED = datetime(2026, 1, 2, 3, 4, 5, 678901, tzinfo=timezone.utc)


def run_row(**changes):
    row = {"id": RUN, "project_id": PROJECT, "execution_outcome": "running", "capture_status": "open",
           "agent_name": "agent", "adapter": "python", "adapter_version": "1.0", "trace_id": None,
           "started_at": None, "finished_at": None, "created_at": CREATED}
    return row | changes


def event_row(**changes):
    row = {"schema_version": "1", "event_id": EVENT, "run_id": RUN, "stream_id": STREAM, "sequence": 3,
           "event_type": "tool.call", "occurred_at": CREATED, "parent_event_ids": [str(PARENT)],
           "payload": {"replay_safe": True}, "trace_id": None, "span_id": None, "invocation_id": None,
           "replay_safe": True}
    return row | changes


class TestRunResource:
    def test_a_run_without_optional_fields(self):
        assert run_resource(run_row()) == {
            "id": str(RUN), "project_id": str(PROJECT), "execution_state": "running",
            "capture_state": "open", "agent_name": "agent", "adapter": "python",
            "adapter_version": "1.0", "started_at": CREATED.isoformat(), "ended_at": None}

    def test_a_run_with_every_field(self):
        started = CREATED + timedelta(seconds=1)
        finished = CREATED + timedelta(seconds=2)
        resource = run_resource(run_row(trace_id="a" * 32, started_at=started, finished_at=finished,
                                        execution_outcome="succeeded", capture_status="sealed"), STREAM)
        assert resource == {
            "id": str(RUN), "project_id": str(PROJECT), "stream_id": str(STREAM),
            "execution_state": "succeeded", "capture_state": "sealed", "agent_name": "agent",
            "adapter": "python", "adapter_version": "1.0", "trace_id": "a" * 32,
            "started_at": started.isoformat(), "ended_at": finished.isoformat()}


class TestEventResource:
    def test_absent_optional_fields_are_omitted(self):
        assert event_resource(event_row()) == {
            "schema_version": "1", "event_id": str(EVENT), "run_id": str(RUN), "stream_id": str(STREAM),
            "sequence": 3, "type": "tool.call", "occurred_at": "2026-01-02T03:04:05.678Z",
            "parent_event_ids": [str(PARENT)], "payload": {"replay_safe": True}}

    def test_present_optional_fields_are_strings(self):
        resource = event_resource(event_row(trace_id="b" * 32, span_id="c" * 16, invocation_id=INVOCATION))
        assert (resource["trace_id"], resource["span_id"], resource["invocation_id"]) == (
            "b" * 32, "c" * 16, str(INVOCATION))

    def test_occurred_at_is_utc_milliseconds(self):
        local = datetime(2026, 1, 2, 5, 4, 5, 9999, tzinfo=timezone(timedelta(hours=2)))
        assert event_resource(event_row(occurred_at=local))["occurred_at"] == "2026-01-02T03:04:05.009Z"
