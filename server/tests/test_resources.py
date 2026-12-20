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


    def test_a_list_row_renders_its_recording_and_omits_a_missing_trace(self):
        recording = UUID("01900000-0000-7000-8000-000000000007")
        assert run_resource(run_row(recording_id=recording)) == {
            "id": str(RUN), "project_id": str(PROJECT), "execution_state": "running",
            "capture_state": "open", "agent_name": "agent", "adapter": "python",
            "adapter_version": "1.0", "started_at": CREATED.isoformat(), "ended_at": None,
            "recording_id": str(recording)}

    def test_a_list_row_without_a_recording_has_a_null_recording(self):
        resource = run_resource(run_row(recording_id=None, trace_id="a" * 32))
        assert resource["recording_id"] is None
        assert resource["trace_id"] == "a" * 32

    def test_the_run_list_renders_items_through_run_resource(self, monkeypatch):
        import asyncio
        from contextlib import asynccontextmanager

        from anvil_server import routes

        rows = [run_row(recording_id=None)]

        class Result:
            def mappings(self):
                return self

            def all(self):
                return rows

        class Connection:
            async def execute(self, *args, **kwargs):
                return Result()

        @asynccontextmanager
        async def connection(engine, project_id):
            yield Connection()

        async def scoped(request, project_id, scope):
            return object(), None

        class Request:
            class app:
                class state:
                    cursor_secret = b"0" * 32

        monkeypatch.setattr(routes, "project_connection", connection)
        monkeypatch.setattr(routes, "scoped", scoped)
        monkeypatch.setattr(routes, "run_resource", lambda row: {"rendered": str(row["id"])})
        page = asyncio.run(routes.list_project_runs(Request(), PROJECT))
        assert page == {"items": [{"rendered": str(RUN)}], "next_cursor": None}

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


class TestRunMetadataContract:
    """A run whose metadata was never captured still matches the published `Run`.

    Rows written before migration 0003, runs imported from an archive with no
    `run.started` metadata and rows inserted directly hold NULL `agent_name`,
    `adapter` and `adapter_version`. The server reports them as `null`, and the
    contract must allow it.
    """

    def test_a_run_without_metadata_renders_null_fields(self):
        resource = run_resource(run_row(agent_name=None, adapter=None, adapter_version=None))
        assert resource["agent_name"] is None
        assert resource["adapter"] is None
        assert resource["adapter_version"] is None

    def test_a_run_without_metadata_validates_against_the_published_schema(self):
        from openapi_schema import published_validator

        validator = published_validator("Run")
        for row in (run_row(agent_name=None, adapter=None, adapter_version=None),
                    run_row(agent_name=None), run_row(adapter=None), run_row(adapter_version=None),
                    run_row(agent_name=None, adapter=None, adapter_version=None, recording_id=None)):
            assert list(validator.iter_errors(run_resource(row))) == []

    def test_the_metadata_fields_stay_required(self):
        from openapi_schema import published_validator

        validator = published_validator("Run")
        resource = run_resource(run_row(agent_name=None, adapter=None, adapter_version=None))
        for field in ("agent_name", "adapter", "adapter_version"):
            assert not validator.is_valid({key: value for key, value in resource.items() if key != field})

    def test_present_metadata_must_still_be_a_bounded_string(self):
        from openapi_schema import published_validator

        validator = published_validator("Run")
        assert not validator.is_valid(run_resource(run_row(agent_name=1)))
        assert not validator.is_valid(run_resource(run_row(adapter="a" * 65)))
        assert not validator.is_valid(run_resource(run_row(agent_name="a" * 257)))
        assert not validator.is_valid(run_resource(run_row(adapter_version="a" * 65)))
