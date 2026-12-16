from datetime import datetime, timedelta, timezone
from uuid import UUID

from anvil_server.events import Event
from anvil_server.routes import imported_run_metadata

RUN = UUID("0199b167-0000-7000-8000-000000000021")
STREAM = UUID("0199b167-0000-7000-8000-000000000031")
T0 = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)


def event(sequence, kind, at, payload=None, trace=None):
    return Event(schema_version="1", event_id=UUID(int=(0x0199B167 << 96) | (7 << 76) | (2 << 62) | sequence),
                 run_id=RUN, stream_id=STREAM, sequence=sequence, type=kind, occurred_at=at,
                 trace_id=trace, payload=payload or {})


def test_no_events_carry_no_metadata():
    assert imported_run_metadata([]) == {
        "agent_name": None, "adapter": None, "adapter_version": None,
        "trace_id": None, "started_at": None, "finished_at": None}


def test_without_run_started_only_the_end_time_is_known():
    events = [event(0, "message.created", T0), event(1, "run.completed", T0 + timedelta(seconds=5))]

    assert imported_run_metadata(events) == {
        "agent_name": None, "adapter": None, "adapter_version": None,
        "trace_id": None, "started_at": None, "finished_at": T0 + timedelta(seconds=5)}


def test_the_earliest_run_started_names_the_run_and_the_latest_event_ends_it():
    trace = "0af7651916cd43dd8448eb211c80319c"
    events = [
        event(0, "run.started", T0 + timedelta(seconds=1),
              {"agent_name": "late", "adapter": "late", "adapter_version": "9"}),
        event(1, "run.started", T0, {"agent_name": "a", "adapter": "x", "adapter_version": "1"}, trace),
        event(2, "run.completed", T0 + timedelta(seconds=9)),
        event(3, "message.created", T0 + timedelta(seconds=3)),
    ]

    assert imported_run_metadata(events) == {
        "agent_name": "a", "adapter": "x", "adapter_version": "1",
        "trace_id": trace, "started_at": T0, "finished_at": T0 + timedelta(seconds=9)}


def test_payload_values_that_are_not_non_empty_strings_are_left_out():
    events = [event(0, "run.started", T0, {"agent_name": 7, "adapter": "", "adapter_version": "1"})]

    metadata = imported_run_metadata(events)

    assert (metadata["agent_name"], metadata["adapter"], metadata["adapter_version"]) == (None, None, "1")
