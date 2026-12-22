from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import threading
import time
import uuid

import pytest

from anvil import (
    AnvilClient, AsyncAnvilClient, CaptureError, CaptureIncomplete, CaptureWarning,
    ExporterConfig, RedactionPolicy, Response, current_run,
)
from anvil._types import uuid7
from anvil_schema import validate

CANARY = "canary-never-export"


class RecordingTransport:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes, str, float]] = []
        self.responses: list[Response | CaptureError] = []
        self.entered = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self.created_id = uuid7()

    def post(self, path: str, body: bytes, idempotency_key: str, timeout: float) -> Response:
        self.calls.append((path, body, idempotency_key, timeout))
        self.entered.set()
        if not self.release.wait(timeout):
            raise CaptureError("test transport timeout")
        if self.responses:
            response = self.responses.pop(0)
            if isinstance(response, CaptureError):
                raise response
            return response
        if path.endswith("/runs"):
            return Response(201, {}, json.dumps({"id": self.created_id, "future_field": True}).encode())
        count = len(json.loads(body)["events"])
        return Response(200, {}, json.dumps({"accepted": count, "duplicates": 0, "future_field": True}).encode())

    @property
    def events(self) -> list[dict]:
        return [e for path, body, _, _ in self.calls if path.endswith("events:batch") for e in json.loads(body)["events"]]


def client(transport: RecordingTransport, **kwargs) -> AnvilClient:
    return AnvilClient(transport=transport, **kwargs)


def assert_contract(events: list[dict]) -> None:
    for event in events:
        validate("event", json.dumps(event))
        assert uuid.UUID(event["event_id"]).version == 7
    streams = {e["stream_id"] for e in events}
    for stream in streams:
        sequences = [e["sequence"] for e in events if e["stream_id"] == stream]
        assert sequences == list(range(len(sequences)))


def test_nested_runs_spans_and_copy_on_capture() -> None:
    transport = RecordingTransport()
    policy = RedactionPolicy(allow=("/content", "/arguments", "/result"))
    with client(transport, redaction=policy) as sdk:
        with sdk.run("outer", run_id=uuid7(), stream_id=uuid7()) as outer:
            assert current_run() is outer
            root = outer.message("user", "hello")
            value = {"items": [1]}
            with outer.span(parent_event_ids=(root,)) as invocation:
                outer.tool_requested("lookup", value)
                value["items"].append(2)
                outer.tool_completed("lookup", {"items": [1]}, "ok")
                with outer.span():
                    outer.message("assistant", "nested")
            with sdk.run("inner", run_id=uuid7(), stream_id=uuid7()) as inner:
                assert current_run() is inner
            assert current_run() is outer
            outer.message("assistant", "done")
        with pytest.raises(CaptureError, match="no active"):
            current_run()
    events = transport.events
    requested = next(e for e in events if e["type"] == "tool.requested")
    completed = next(e for e in events if e["type"] == "tool.completed")
    assert requested["payload"]["arguments"] == {"items": [1]}
    assert requested["invocation_id"] == completed["invocation_id"] == invocation
    assert requested["parent_event_ids"] == [root]
    assert_contract(events)


def test_explicit_invocation_handles_are_stable_and_distinct() -> None:
    transport = RecordingTransport()
    with client(transport) as sdk:
        with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            parent = run.message("user", "hello")
            first = run.invocation(parent_event_ids=(parent,))
            second = run.invocation()
            run.emit("tool.requested", {
                "tool_name": "lookup", "arguments": {},
            }, invocation=first)
            run.emit("tool.completed", {
                "tool_name": "lookup", "arguments": {}, "result": {},
            }, invocation=first)
            run.emit("model.requested", {
                "model": "offline", "request": {},
            }, invocation=second)
    requested, completed, model = [
        event for event in transport.events
        if event["type"] in {"tool.requested", "tool.completed", "model.requested"}
    ]
    assert requested["span_id"] == completed["span_id"] == first.span_id
    assert requested["invocation_id"] == completed["invocation_id"] == first.invocation_id
    assert requested["parent_event_ids"] == completed["parent_event_ids"] == [parent]
    assert model["invocation_id"] == second.invocation_id != first.invocation_id
    assert model["span_id"] == second.span_id != first.span_id


def test_run_creation_is_typed_and_redacted_before_http() -> None:
    transport = RecordingTransport()
    with client(transport, project_id=uuid7(), redaction=RedactionPolicy(patterns=(CANARY,))) as sdk:
        run = sdk.run("agent-" + CANARY, input={"password": CANARY})
        assert CANARY not in repr(run._start)
        with run:
            assert run.run_id == transport.created_id
    assert CANARY.encode() not in b"".join(call[1] for call in transport.calls)
    assert set(json.loads(transport.calls[0][1])) == {"agent_name", "adapter", "adapter_version", "trace_id"}
    assert_contract(transport.events)


def test_original_exception_and_context_restored() -> None:
    transport = RecordingTransport()
    original = RuntimeError(CANARY)
    with client(transport) as sdk:
        with pytest.raises(RuntimeError) as caught:
            with sdk.run("failure", run_id=uuid7(), stream_id=uuid7()):
                raise original
        assert caught.value is original
        with pytest.raises(CaptureError):
            current_run()
    assert CANARY.encode() not in b"".join(call[1] for call in transport.calls)
    assert transport.events[-1]["type"] == "run.failed"


def test_capture_cleanup_error_does_not_replace_agent_exception() -> None:
    transport = RecordingTransport()
    with client(transport) as sdk:
        with pytest.warns(CaptureWarning, match="terminal capture failed"):
            with pytest.raises(KeyError, match="original"):
                with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()):
                    sdk.close()
                    raise KeyError("original")
    with pytest.raises(CaptureError):
        current_run()


def test_async_context_cancellation_and_task_isolation() -> None:
    async def scenario() -> None:
        transport = RecordingTransport()
        async with AsyncAnvilClient(transport=transport) as sdk:
            started = asyncio.Event()

            async def cancelled() -> None:
                async with sdk.run("cancelled", run_id=uuid7(), stream_id=uuid7()) as run:
                    started.set()
                    assert current_run() is run
                    await asyncio.Event().wait()

            task = asyncio.create_task(cancelled())
            await started.wait()
            with pytest.raises(CaptureError):
                current_run()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            async with sdk.run("survivor", run_id=uuid7(), stream_id=uuid7()) as survivor:
                survivor.message("assistant", "still running")
        assert sum(e["type"] == "run.failed" for e in transport.events) == 1
        assert_contract(transport.events)

    asyncio.run(scenario())


def test_redaction_allows_only_selected_fields_and_scrubs_nested_secrets() -> None:
    transport = RecordingTransport()
    policy = RedactionPolicy(
        allow=("/request/messages", "/content", "/arguments", "/result", "/response"),
        deny=("/request/messages/0/private", "/arguments/a~1b/~0key"),
        patterns=(CANARY,),
    )
    with client(transport, redaction=policy) as sdk:
        with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            run.model_requested("model", {
                "messages": [{"text": CANARY, "private": "do-not-export", "api_key": "key"}],
                "headers": {"arbitrary": CANARY},
            })
            run.message("user", {"token": CANARY, "text": "Bearer abc123 and sk-abc123", CANARY: "value"})
            run.tool_requested("lookup", {"a/b": {"~key": "hidden-value"}, "safe": [CANARY]})
            run.tool_completed("lookup", {}, {"password": CANARY})
            run.model_completed("model", {"text": CANARY})
            run.emit("model.failed", {"model": "model", "error": {"type": CANARY, "message": CANARY}})
            run.emit("message.created", {"role": "user", "content": "safe", "unknown": CANARY})
    wire = b"".join(c[1] for c in transport.calls)
    for secret in (CANARY.encode(), b"do-not-export", b"hidden-value", b"abc123", b"sk-abc123"):
        assert secret not in wire
    request = next(e["payload"] for e in transport.events if e["type"] == "model.requested")
    assert set(request["request"]) == {"messages"}
    assert not request["replay_safe"]
    assert_contract(transport.events)


def test_stream_fragments_and_errors_never_enter_buffers() -> None:
    transport = RecordingTransport()
    transport.release.clear()
    sdk = client(transport, redaction=RedactionPolicy(allow=("/chunk",)))
    with sdk.run("stream", run_id=uuid7(), stream_id=uuid7()) as run:
        for i, fragment in enumerate((CANARY[:8], CANARY[8:])):
            run.model_chunk(i, fragment)
        run.emit("tool.failed", {"tool_name": "tool", "arguments": CANARY, "error": {"type": "Error", "message": CANARY}})
        for entry in sdk._exporter._queue:
            assert CANARY[:8].encode() not in entry.wire
            assert CANARY[8:].encode() not in entry.wire
    transport.release.set()
    sdk.close()
    assert all(not e["payload"]["replay_safe"] for e in transport.events if e["type"] == "model.chunk")
    assert_contract(transport.events)


@pytest.mark.parametrize("event_type,payload", [
    ("unknown.type", {}),
    ("message.created", {"role": "invalid", "content": "hello"}),
    ("model.requested", {"model": "model"}),
    ("model.chunk", {"chunk_index": -1, "chunk": "text"}),
    ("message.created", {"role": "user", "content": float("nan")}),
])
def test_rejected_events_never_export(event_type, payload) -> None:
    transport = RecordingTransport()
    with client(transport, redaction=RedactionPolicy(allow=("/content",))) as sdk:
        with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            with pytest.raises((CaptureError, ValueError)):
                run.emit(event_type, payload)
    assert [e["type"] for e in transport.events] == ["run.started", "run.completed"]


@pytest.mark.parametrize("kwargs", [
    {"schema_version": "2"}, {"project_id": "not-a-uuid"},
])
def test_client_rejects_bad_contract_parameters(kwargs) -> None:
    with pytest.raises(ValueError):
        client(RecordingTransport(), **kwargs)


def test_invalid_context_lifetimes_and_identifiers() -> None:
    transport = RecordingTransport()
    with client(transport) as sdk:
        with pytest.raises(ValueError):
            sdk.run("agent", run_id=uuid7(), stream_id=uuid7(), trace_id="bad")
        run = sdk.run("agent", run_id=uuid7(), stream_id=uuid7())
        with pytest.raises(CaptureError):
            run.message("user", "outside")
        with run:
            with pytest.raises(CaptureError):
                run.__enter__()
            with pytest.raises(ValueError):
                with run.span(parent_event_ids=("invalid",)):
                    pass
        with pytest.raises(CaptureError):
            run.message("user", "outside")
        with pytest.raises(CaptureError):
            run.__enter__()
    with pytest.raises(CaptureError):
        sdk.run("agent", run_id=uuid7(), stream_id=uuid7()).__enter__()


def test_overflow_is_nonblocking_bounded_and_emits_gap() -> None:
    transport = RecordingTransport()
    transport.release.clear()
    sdk = client(transport, exporter=ExporterConfig(max_events=2, request_timeout=2))
    with pytest.warns(CaptureWarning):
        with sdk.run("overflow", run_id=uuid7(), stream_id=uuid7()) as run:
            assert transport.entered.wait(1)
            start = time.monotonic()
            for _ in range(10):
                run.message("user", CANARY)
            assert time.monotonic() - start < 1
            assert sdk.status.buffered_events == 2  # includes the in-flight request
            assert sdk.status.buffered_bytes <= sdk._exporter.config.max_bytes
    transport.release.set()
    with pytest.raises(CaptureIncomplete):
        sdk.close()
    gaps = [e for e in transport.events if e["type"] == "capture.gap"]
    assert gaps and gaps[0]["payload"]["reason"] == "buffer_overflow"
    assert sum(e["payload"]["expected_count"] for e in gaps) == sdk.status.dropped_events
    assert not sdk._exporter._thread.is_alive()
    assert_contract(transport.events)


@pytest.mark.parametrize(("config", "streams"), [
    (ExporterConfig(max_events=1, max_bytes=1, request_timeout=10), 3),
    (ExporterConfig(max_bytes=1, request_timeout=10), 130),
    # Past the 1024 streams the reverted fold allowed their own marker (#520).
    (ExporterConfig(max_bytes=1, request_timeout=10), 1100),
], ids=["max-events-1", "130-streams", "1100-streams"])
def test_every_stream_that_drops_an_event_gets_a_gap_marker(config, streams, restore_run_context) -> None:
    """Issue #518: once other streams hold pending markers, a further stream's drop still gets one.

    Without its marker the stream's surviving events are contiguous on the
    wire, so the server would seal the run complete with an event missing.
    """
    transport = RecordingTransport()
    transport.release.clear()
    sdk = client(transport, exporter=config)
    run_id, stream_ids = uuid7(), [uuid7() for _ in range(streams)]
    with pytest.warns(CaptureWarning):
        for index, stream_id in enumerate(stream_ids):
            with sdk.run("agent", run_id=run_id, stream_id=stream_id):
                pass
            if index == 0:
                # The worker holds the first stream's marker, so the others
                # stay pending: more streams than the old limit of
                # min(max_events, 128) pending markers, plus that one.
                assert transport.entered.wait(5)
    transport.release.set()
    with pytest.raises(CaptureIncomplete):
        sdk.close()
    gaps = [e for e in transport.events if e["type"] == "capture.gap"]
    assert {e["stream_id"] for e in gaps} == set(stream_ids)
    assert {e["payload"]["reason"] for e in gaps} == {"buffer_overflow"}
    assert sum(e["payload"]["expected_count"] for e in gaps) == sdk.status.dropped_events == 2 * streams
    assert sdk.status.pending_gaps == 0


@pytest.fixture
def restore_run_context():
    """Leave the anvil_run and anvil_scope contextvars as the test found them."""
    from anvil._client import _CURRENT, _SCOPE

    current, scope = _CURRENT.set(None), _SCOPE.set(None)
    yield
    _SCOPE.reset(scope)
    _CURRENT.reset(current)


class _HoldsEveryBatch:
    """Holds every request, so the first event stays in flight and later ones overflow."""

    def __init__(self) -> None:
        self.entered, self.release = threading.Event(), threading.Event()

    def post(self, path: str, body: bytes, idempotency_key: str, timeout: float) -> Response:
        self.entered.set()
        self.release.wait(timeout)
        raise CaptureError("test transport timeout")


def _dropped_event(run_id: str, stream_id: str) -> dict:
    return {
        "schema_version": "1", "event_id": uuid7(), "run_id": run_id, "stream_id": stream_id,
        "sequence": 0, "type": "run.started", "occurred_at": "2026-01-01T00:00:00.000Z",
        "trace_id": uuid.uuid4().hex, "span_id": uuid.uuid4().hex[:16], "parent_event_ids": [],
        "invocation_id": uuid7(), "payload": {"agent_name": "agent", "adapter": None, "adapter_version": None},
    }


def test_a_pending_gap_marker_holds_only_its_own_fields(restore_run_context) -> None:
    """Issue #520: pending-gap memory grows with lossy streams, so each marker is small.

    A pending marker keeps the dropped event's identifiers, its position, its
    reason and its count, and is built into an event only when it is sent or
    spooled: it holds no event dict and no wire bytes.
    """
    import gc
    import tracemalloc

    from anvil._exporter import Exporter, _PendingGap
    from anvil._types import Sequence

    transport = _HoldsEveryBatch()
    exporter = Exporter(transport, ExporterConfig(max_events=1, request_timeout=10, max_attempts=1))
    try:
        assert exporter.submit(_dropped_event(uuid7(), uuid7()), Sequence())
        assert transport.entered.wait(5)
        streams = [(uuid7(), uuid7(), Sequence()) for _ in range(2000)]
        gc.collect()
        tracemalloc.start()
        try:
            before = tracemalloc.get_traced_memory()[0]
            for run_id, stream_id, sequence in streams:
                assert not exporter.submit(_dropped_event(run_id, stream_id), sequence)
            gc.collect()
            per_stream = (tracemalloc.get_traced_memory()[0] - before) / len(streams)
        finally:
            tracemalloc.stop()
        assert len(exporter._gaps) == len(streams)
        for marker in exporter._gaps.values():
            assert type(marker) is _PendingGap and not hasattr(marker, "__dict__")
            assert {type(getattr(marker, name)) for name in _PendingGap.__slots__} <= {str, int, Sequence}
        # About 2.6 KiB each when a marker held a built event and its wire bytes.
        assert per_stream < 1024, per_stream
    finally:
        transport.release.set()
        with contextlib.suppress(CaptureIncomplete):
            exporter.close(5)


def test_size_limit_gap_and_byte_limit() -> None:
    for config, reason in [
        (ExporterConfig(), "size_limit"),
        (ExporterConfig(max_bytes=1024), "buffer_overflow"),
    ]:
        transport = RecordingTransport()
        sdk = client(transport, exporter=config, redaction=RedactionPolicy(allow=("/content",)))
        with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            with pytest.warns(CaptureWarning):
                run.message("user", "x" * (300 * 1024 if reason == "size_limit" else 10 * 1024))
        with pytest.raises(CaptureIncomplete):
            sdk.close()
        assert any(e["type"] == "capture.gap" and e["payload"]["reason"] == reason for e in transport.events)


def test_attaching_to_a_run_records_on_its_stream_without_creating_one() -> None:
    transport = RecordingTransport()
    run_id, stream_id = uuid7(), uuid7()
    with client(transport) as sdk:
        with sdk.run("agent", run_id=run_id, stream_id=stream_id) as run:
            assert (run.run_id, run.stream_id) == (run_id, stream_id)
    assert not [path for path, _, _, _ in transport.calls if path.endswith("/runs")]
    assert {(e["run_id"], e["stream_id"]) for e in transport.events} == {(run_id, stream_id)}
    assert [e["sequence"] for e in transport.events] == [0, 1]


@pytest.mark.parametrize(("arguments", "message"), [
    ({"run_id": "RUN"}, "run_id requires the run's stream_id"),
    ({"stream_id": "STREAM"}, "stream_id requires run_id"),
    ({"run_id": "RUN", "stream_id": "not-a-uuid"}, "expected UUIDv7"),
])
def test_attaching_needs_both_identifiers_and_fails_before_any_request(arguments, message) -> None:
    transport = RecordingTransport()
    identifiers = {"RUN": uuid7(), "STREAM": uuid7()}
    arguments = {key: identifiers.get(value, value) for key, value in arguments.items()}
    with client(transport) as sdk:
        with pytest.raises(ValueError, match=message):
            sdk.run("agent", **arguments)
    assert transport.calls == []


def server_measured_bytes(event: dict) -> int:
    """Bytes the server counts for one event: its own re-serialization of every field.

    The server adds ``replay_safe`` and writes microsecond timestamps; it does
    not escape non-ASCII text, so the payload never grows.
    """
    stored = {**event, "occurred_at": event["occurred_at"][:-1] + "000Z",
              "replay_safe": event.get("replay_safe", False)}
    return len(json.dumps(stored, ensure_ascii=False, separators=(",", ":")).encode())


@pytest.mark.parametrize(("spare", "reason"), [(0, None), (1, "size_limit")])
def test_the_event_size_limit_leaves_room_for_the_servers_measure(spare, reason) -> None:
    from anvil._exporter import SERVER_EVENT_OVERHEAD

    probe = RecordingTransport()
    with client(probe, redaction=RedactionPolicy(allow=("/content",))) as sdk:
        with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            run.message("user", "")
    [empty] = [e for e in probe.events if e["type"] == "message.created"]
    base = len(json.dumps(empty, separators=(",", ":")).encode())
    content = "x" * (256 * 1024 - SERVER_EVENT_OVERHEAD - base + spare)

    transport = RecordingTransport()
    sdk = client(transport, redaction=RedactionPolicy(allow=("/content",)))
    with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
        if reason:
            with pytest.warns(CaptureWarning):
                run.message("user", content)
        else:
            run.message("user", content)
    if reason:
        with pytest.raises(CaptureIncomplete):
            sdk.close()
    else:
        sdk.close()
    gaps = [e["payload"]["reason"] for e in transport.events if e["type"] == "capture.gap"]
    messages = [e for e in transport.events if e["type"] == "message.created"]
    assert gaps == ([reason] if reason else [])
    assert [len(json.dumps(e, separators=(",", ":")).encode()) + SERVER_EVENT_OVERHEAD
            for e in messages] == ([] if reason else [256 * 1024])


def test_a_backlog_of_large_events_is_sent_in_batches_the_server_accepts() -> None:
    transport = RecordingTransport()
    sdk = client(transport, exporter=ExporterConfig(request_timeout=120.0),
                 redaction=RedactionPolicy(allow=("/content",)))
    transport.release.clear()
    # Hold the first request until the whole backlog is queued, as a slow
    # server would. Releasing on emission finishing, not on a timer, keeps
    # the test independent of how fast this machine emits.
    with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
        for index in range(900):
            run.message("user", f"{index:06d}" + "x" * 10_000)
        assert transport.entered.wait(30)
        transport.release.set()
    sdk.close(timeout=60)
    batches = [json.loads(body)["events"] for path, body, _, _ in transport.calls
               if path.split("?")[0].endswith("events:batch")]
    assert sdk.status.dropped_events == 0
    assert sum(len(batch) for batch in batches) == 902
    assert max(len(batch) for batch in batches) > 300
    for batch in batches:
        assert sum(server_measured_bytes(event) for event in batch) <= 4 * 1024 * 1024


class TimeoutRecordingTransport(RecordingTransport):
    """Records the timeout each request asks for but never waits for it.

    The hold ends only when the test releases it, never because the requested
    timeout ran out, so no attempt times out and the recorded timeouts do not
    depend on how fast this machine queues the backlog (issue #492).
    """

    def post(self, path: str, body: bytes, idempotency_key: str, timeout: float) -> Response:
        self.entered.set()
        assert self.release.wait(60), "the test never released the held batch"
        # Released, so the parent records the call and answers without waiting.
        return super().post(path, body, idempotency_key, timeout)


def _backlog_batch_calls(config: ExporterConfig) -> list[tuple[bytes, float]]:
    """Queue a backlog behind a held first batch and return each batch request's body and timeout."""
    transport = TimeoutRecordingTransport()
    sdk = client(transport, exporter=config, redaction=RedactionPolicy(allow=("/content",)))
    transport.release.clear()
    with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
        for index in range(900):
            run.message("user", f"{index:06d}" + "x" * 10_000)
        assert transport.entered.wait(30)
        transport.release.set()
    sdk.close(timeout=60)
    assert not sdk.status.incomplete, sdk.status
    batches = [(body, key, timeout) for path, body, key, timeout in transport.calls
               if path.split("?")[0].endswith("events:batch")]
    # Each batch was attempted exactly once, so the timeouts below are the
    # ones the exporter chose for each batch, not those of a retry.
    keys = [key for _, key, _ in batches]
    assert len(set(keys)) == len(keys), keys
    return [(body, timeout) for body, _, timeout in batches]


def test_request_timeout_scales_with_the_size_of_the_batch() -> None:
    # A full batch costs the server more than a second to redact and store
    # (issue #492), so its request gets time in proportion to its bytes;
    # request_timeout stays the floor, so small requests still fail fast.
    calls = _backlog_batch_calls(ExporterConfig())
    mib = 1024 * 1024
    assert [timeout for _, timeout in calls] == [max(1.0, 2.0 * len(body) / mib) for body, _ in calls]
    largest = max(calls, key=lambda call: len(call[0]))
    assert len(largest[0]) > 3.5 * mib
    assert largest[1] > 7.0


def test_request_timeout_scaling_is_configurable() -> None:
    mib = 1024 * 1024
    calls = _backlog_batch_calls(ExporterConfig(request_timeout=0.5, request_timeout_per_mib=5.0))
    assert [timeout for _, timeout in calls] == [max(0.5, 5.0 * len(body) / mib) for body, _ in calls]
    assert max(timeout for _, timeout in calls) > 5.0 * 3.5  # A full batch gets the per-MiB rate.
    fixed = _backlog_batch_calls(ExporterConfig(request_timeout=30.0, request_timeout_per_mib=0.0))
    assert {timeout for _, timeout in fixed} == {30.0}


def test_exporter_config_timeout_for_a_request_body() -> None:
    config = ExporterConfig()
    assert config.timeout_for(0) == 1.0
    assert config.timeout_for(512 * 1024) == 1.0
    assert config.timeout_for(4 * 1024 * 1024) == 8.0
    assert ExporterConfig(request_timeout=10.0).timeout_for(4 * 1024 * 1024) == 10.0


@pytest.mark.parametrize("first", [
    Response(429, {"Retry-After": "0"}, b""),
    Response(503, {}, b""),
    CaptureError("network timeout"),
])
def test_retries_preserve_identity_and_request_bytes(first) -> None:
    transport = RecordingTransport()
    transport.responses = [first]
    with client(transport) as sdk:
        with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()):
            pass
    assert transport.calls[0][1:3] == transport.calls[1][1:3]
    assert transport.calls[0][3] == 1.0
    for _, body, _, _ in transport.calls:
        for event in json.loads(body)["events"]:
            validate("event", json.dumps(event))


@pytest.mark.parametrize("response", [
    Response(409, {}, b""),
    Response(401, {}, b""),
    Response(200, {}, b"not-json"),
    Response(200, {}, b'{"accepted":0,"duplicates":0}'),
    Response(200, {}, b'{"accepted":true,"duplicates":0}'),
    Response(429, {"Retry-After": "600"}, b""),
    Response(429, {"Retry-After": "bad-date"}, b""),
])
def test_terminal_export_failure_is_explicit_and_not_retried(response) -> None:
    transport = RecordingTransport()
    transport.responses = [response]
    sdk = client(transport)
    with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()):
        pass
    with pytest.raises(CaptureIncomplete):
        sdk.close()
    assert sdk.status.failed_batches == 1
    assert any(e["type"] == "capture.gap" for e in transport.events)
    first_key = transport.calls[0][2]
    assert sum(c[2] == first_key for c in transport.calls) == 1


def test_flush_deadline_close_interrupts_retry_backoff() -> None:
    transport = RecordingTransport()
    transport.responses = [Response(429, {"Retry-After": "5"}, b"")]
    sdk = client(transport)
    with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()):
        pass
    assert transport.entered.wait(1)
    before = time.monotonic()
    with pytest.raises(CaptureIncomplete):
        sdk.close(timeout=0.02)
    assert time.monotonic() - before < 0.5
    sdk._exporter._thread.join(1)
    assert not sdk._exporter._thread.is_alive()


def test_async_flush_cancellation_does_not_block_loop_or_lose_worker() -> None:
    async def scenario() -> None:
        transport = RecordingTransport()
        transport.release.clear()
        sdk = AsyncAnvilClient(transport=transport)
        async with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()):
            pass
        task = asyncio.create_task(sdk.flush())
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        transport.release.set()
        await sdk.close()
        assert not sdk._exporter._thread.is_alive()

    asyncio.run(scenario())


def test_policy_rejects_invalid_pointers_patterns_and_json() -> None:
    for path in ("", "content", "/a~2b"):
        with pytest.raises(ValueError):
            RedactionPolicy(deny=(path,))
    with pytest.raises(re.error, match="unterminated"):
        RedactionPolicy(patterns=("[",))
    policy = RedactionPolicy(allow=("/content",))
    with pytest.raises(ValueError, match="finite JSON"):
        policy.apply("message.created", {"role": "user", "content": object()})


@pytest.mark.parametrize("kwargs", [
    {"max_events": 0}, {"max_bytes": -1}, {"batch_events": 501},
    {"batch_bytes": 4 * 1024 * 1024 + 1}, {"request_timeout": float("nan")},
    {"max_attempts": 0}, {"max_retry_delay": 0},
    {"request_timeout_per_mib": -1.0}, {"request_timeout_per_mib": float("nan")},
    {"request_timeout_per_mib": float("inf")},
])
def test_invalid_exporter_config(kwargs) -> None:
    with pytest.raises(ValueError):
        ExporterConfig(**kwargs)


class ContiguousServer(RecordingTransport):
    """Fake server that enforces strict per-stream sequence contiguity like the real one."""

    def __init__(self) -> None:
        super().__init__()
        self.expected: dict[str, int] = {}
        self.stored: list[dict] = []
        self.statuses: list[int] = []

    def post(self, path: str, body: bytes, idempotency_key: str, timeout: float) -> Response:
        if self.responses or not path.split("?")[0].endswith("events:batch"):
            response = super().post(path, body, idempotency_key, timeout)
            self.statuses.append(response.status)
            return response
        self.calls.append((path, body, idempotency_key, timeout))
        events = json.loads(body)["events"]
        start = self.expected.get(events[0]["stream_id"], 0)
        if [e["sequence"] for e in events] != list(range(start, start + len(events))):
            self.statuses.append(409)
            return Response(409, {}, b'{"code":"conflict"}')
        self.expected[events[0]["stream_id"]] = start + len(events)
        self.stored.extend(events)
        self.statuses.append(200)
        return Response(200, {}, json.dumps({"accepted": len(events), "duplicates": 0}).encode())


@pytest.mark.parametrize("refusals", [
    [Response(503, {}, b"")] * 3,
    [Response(429, {"Retry-After": "0"}, b""), Response(503, {}, b""),
     Response(429, {"Retry-After": "0"}, b"")],
    [Response(429, {"Retry-After": "30"}, b"")],
    [Response(503, {}, b""), Response(429, {"Retry-After": "30"}, b"")],
])
def test_refused_batch_reuses_sequences_so_later_events_are_stored(refusals) -> None:
    transport = ContiguousServer()
    sdk = client(transport)
    with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
        sdk.flush()
        transport.responses = list(refusals)
        run.message("user", "lost")
        with pytest.raises(CaptureIncomplete):
            sdk.flush()
        for _ in range(5):
            run.message("user", "kept")
    with pytest.raises(CaptureIncomplete):
        sdk.close()
    assert 409 not in transport.statuses
    assert sdk.status.failed_batches == 1
    assert sdk.status.dropped_events == 1
    stored = transport.stored
    assert [e["sequence"] for e in stored] == list(range(len(stored)))
    gaps = [e for e in stored if e["type"] == "capture.gap"]
    assert len(gaps) == 1
    assert gaps[0]["payload"]["reason"] == "exporter_failure"
    assert gaps[0]["payload"]["expected_count"] == 1
    assert gaps[0]["payload"]["after_sequence"] == gaps[0]["sequence"] - 1
    assert [e["type"] for e in stored].count("message.created") == 5
    assert stored[0]["type"] == "run.started" and stored[-1]["type"] == "run.completed"
    assert_contract(stored)


@pytest.mark.parametrize("failures", [
    [CaptureError("network timeout"), Response(503, {}, b""), Response(503, {}, b"")],
    [Response(503, {}, b""), Response(502, {}, b""), Response(503, {}, b"")],
    [Response(503, {}, b""), CaptureError("network timeout"), Response(429, {"Retry-After": "30"}, b"")],
    [Response(500, {}, b""), Response(503, {}, b""), Response(503, {}, b"")],
    [Response(409, {}, b"")],
    [Response(401, {}, b"")],
])
def test_ambiguous_or_terminal_failure_never_reuses_sequences(failures) -> None:
    transport = RecordingTransport()
    sdk = client(transport)
    with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
        sdk.flush()
        transport.responses = list(failures)
        run.message("user", "lost")
        with pytest.raises(CaptureIncomplete):
            sdk.flush()
        run.message("user", "later")
    with pytest.raises(CaptureIncomplete):
        sdk.close()
    assert sdk.status.failed_batches == 1
    sent = transport.events
    failed = next(e for e in sent if e["type"] == "message.created")
    gap = next(e for e in sent if e["type"] == "capture.gap")
    assert failed["sequence"] == 1
    assert gap["sequence"] > failed["sequence"]
    assert [e["sequence"] for e in sent if e["event_id"] not in (failed["event_id"], gap["event_id"])
            and e["type"] != "run.started"] == [3, 4]
    # Each event_id owns its own wire sequence: nothing was renumbered onto a used slot.
    assert len({e["sequence"] for e in sent}) == len({e["event_id"] for e in sent})


def test_refused_gap_marker_is_sent_later_so_the_loss_stays_visible() -> None:
    # An outage long enough to refuse the lost batch and then its gap marker:
    # the marker must still reach the server, or later events would be stored
    # contiguously with nothing recording the loss (ADR 0003).
    transport = ContiguousServer()
    sdk = client(transport)
    with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
        sdk.flush()
        transport.responses = [Response(503, {}, b"")] * 6
        run.message("user", "lost")
        with pytest.raises(CaptureIncomplete):
            sdk.flush()
        for _ in range(2):
            run.message("user", "kept")
    with pytest.raises(CaptureIncomplete):
        sdk.close()
    assert 409 not in transport.statuses
    stored = transport.stored
    assert [e["sequence"] for e in stored] == list(range(len(stored)))
    types = [e["type"] for e in stored]
    assert types.count("capture.gap") == 1 and types.count("message.created") == 2
    # Queued events go before gap markers, so a retried marker can follow
    # run.completed; the server accepts it until the run is sealed.
    assert types[0] == "run.started" and "run.completed" in types
    assert sdk.status.failed_batches == 1 and sdk.status.dropped_events == 1
    [gap] = [e for e in stored if e["type"] == "capture.gap"]
    assert gap["payload"]["expected_count"] == 1
    assert gap["payload"]["after_sequence"] == gap["sequence"] - 1
    assert_contract(stored)


class _BatchServer:
    """A local HTTP server that acknowledges every event batch and records its event ids.

    It holds the first batch for half a second, so later evidence is still queued meanwhile.
    """

    def __init__(self) -> None:
        import http.server

        # The server runs in the parent, so a forked child's batches land here too.
        received: list[str] = []
        self.received = received
        first = threading.Lock()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                if first.acquire(blocking=False):
                    time.sleep(0.5)
                events = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["events"]
                received.extend(event["event_id"] for event in events)
                body = json.dumps({"accepted": len(events), "duplicates": 0}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork is POSIX only")
def test_a_forked_child_delivers_its_events_and_the_parent_delivers_its_own_once() -> None:
    import warnings

    from anvil import HTTPTransport

    server = _BatchServer()
    try:
        sdk = AnvilClient(project_id=uuid7(), transport=HTTPTransport(server.endpoint, "key"),
                          exporter=ExporterConfig(request_timeout=5.0),
                          redaction=RedactionPolicy(allow=("/content",)))
        with sdk.run("parent", run_id=uuid7(), stream_id=uuid7()) as run:
            parent_events = [run.message("user", f"parent {index}") for index in range(3)]
        # The first batch is held by the server, so this run is still queued at
        # the fork. That unsent evidence is the parent's alone.
        with sdk.run("parent-again", run_id=uuid7(), stream_id=uuid7()) as run:
            parent_events += [run.message("user", f"parent again {index}") for index in range(3)]
        assert sdk.status.buffered_events > 0
        read, write = os.pipe()
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            child = os.fork()
        if child == 0:  # pragma: no cover - runs in the forked child
            os.close(read)
            try:
                with sdk.run("child", run_id=uuid7(), stream_id=uuid7()) as run:
                    emitted = [run.message("user", f"child {index}") for index in range(3)]
                sdk.flush(5)
                os.write(write, json.dumps(emitted).encode())
                os._exit(0)
            except BaseException as error:
                os.write(write, json.dumps({"error": repr(error), "status": repr(sdk.status)}).encode())
                os._exit(1)
        os.close(write)
        with os.fdopen(read) as pipe:
            report = json.loads(pipe.read() or "null")
        _, status = os.waitpid(child, 0)
        assert os.waitstatus_to_exitcode(status) == 0, report
        sdk.flush(5)
        sdk.close()
        received = list(server.received)
        assert set(report) <= set(received)
        assert [received.count(event_id) for event_id in parent_events] == [1] * 6
        assert len(received) == len(set(received))
    finally:
        server.close()


def _child_after_fork(exporter):
    """Leave ``exporter`` as a fork leaves it in the child: state intact, worker gone."""
    exporter._stop.set()
    with exporter._condition:
        exporter._condition.notify_all()
    exporter._thread.join(5)
    assert not exporter._thread.is_alive()
    exporter._stop.clear()


def test_a_forked_child_starts_an_empty_exporter_of_its_own() -> None:
    from anvil._exporter import ExportStatus, _after_fork_in_child

    transport = RecordingTransport()
    sdk = client(transport, redaction=RedactionPolicy(allow=("/content",)))
    exporter = sdk._exporter
    _child_after_fork(exporter)
    with sdk.run("parent", run_id=uuid7(), stream_id=uuid7()) as run:
        run.message("user", "queued before the fork")
    exporter._dropped, exporter._failed = 2, 3
    exporter._gaps[("run", "stream")] = exporter._queue[0]
    old_condition, old_stop, old_thread = exporter._condition, exporter._stop, exporter._thread

    _after_fork_in_child()

    assert exporter.status == ExportStatus(0, 0, 0, 0, 0, False)
    assert exporter._condition is not old_condition
    assert exporter._stop is not old_stop and not exporter._stop.is_set()
    assert exporter._thread is not old_thread and exporter._thread.is_alive()
    # A daemon worker never keeps an exiting process alive; the name identifies it in dumps.
    assert [(thread.name, thread.daemon) for thread in (old_thread, exporter._thread)] == [
        ("anvil-exporter", True), ("anvil-exporter", True)]
    assert exporter._active is False
    with sdk.run("child", run_id=uuid7(), stream_id=uuid7()) as run:
        sent = run.message("user", "after the fork")
    sdk.flush(5)
    sdk.close()
    assert [e["payload"].get("content") for e in transport.events if e["type"] == "message.created"] == [
        "after the fork"]
    assert sent in {e["event_id"] for e in transport.events}


def test_a_forked_child_never_spools_the_parents_in_flight_batch(tmp_path) -> None:
    from anvil import SpoolConfig
    from anvil._exporter import _after_fork_in_child

    sdk = client(RecordingTransport(), redaction=RedactionPolicy(allow=("/content",)),
                 spool=SpoolConfig(directory=tmp_path / "spool"))
    exporter = sdk._exporter
    _child_after_fork(exporter)
    with sdk.run("parent", run_id=uuid7(), stream_id=uuid7()) as run:
        run.message("user", "in flight at the fork")
    # The parent's worker had this batch out on the wire when the process forked.
    with exporter._condition:
        exporter._in_flight = list(exporter._queue)
        exporter._queue.clear()
    assert exporter._in_flight

    _after_fork_in_child()

    assert exporter._in_flight == []
    sdk.close()
    # Spooling it in the child as well would deliver the parent's evidence twice.
    assert sdk.spool.status.records == 0


def test_a_closed_exporter_stays_closed_in_a_forked_child() -> None:
    from anvil._exporter import _after_fork_in_child

    sdk = client(RecordingTransport())
    sdk.close()
    _after_fork_in_child()
    assert sdk.status.closed
    assert not sdk._exporter._thread.is_alive()


def test_every_exporter_lock_is_held_across_a_fork() -> None:
    from anvil._exporter import _after_fork_in_parent, _before_fork

    clients = [client(RecordingTransport()), client(RecordingTransport())]

    def free(sdk) -> bool:
        """Whether another thread can take the exporter's lock right now."""
        outcome = []

        def attempt() -> None:
            outcome.append(sdk._exporter._condition.acquire(False))
            if outcome[0]:
                sdk._exporter._condition.release()

        thread = threading.Thread(target=attempt)
        thread.start()
        thread.join()
        return outcome[0]

    _before_fork()
    try:
        assert [free(sdk) for sdk in clients] == [False, False]
    finally:
        _after_fork_in_parent()
    assert [free(sdk) for sdk in clients] == [True, True]
    for sdk in clients:
        sdk.close()


class _PausingLock:
    """A sequence lock that, once armed, keeps its next holder inside until resumed."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.armed = False
        self.held = threading.Event()
        self.resume = threading.Event()

    def __enter__(self) -> None:
        self._lock.acquire()
        if self.armed:
            self.armed = False
            self.held.set()
            self.resume.wait(10)

    def __exit__(self, *exc) -> None:
        self._lock.release()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork is POSIX only")
def test_a_child_forked_while_the_worker_releases_a_refused_batch_still_captures() -> None:
    import signal
    import warnings

    transport = RecordingTransport()
    transport.responses = [Response(503, {}, b"")]
    transport.release.clear()
    sdk = client(transport, exporter=ExporterConfig(max_attempts=1, request_timeout=5.0),
                 redaction=RedactionPolicy(allow=("/content",)))
    capture = sdk.run("agent", run_id=uuid7(), stream_id=uuid7())
    lock = capture._sequence._lock = _PausingLock()
    with capture as run:
        # The worker is posting run.started. Once the server refuses it, the
        # next time the worker takes the stream's lock is in release_export.
        assert transport.entered.wait(5)
        lock.armed = True
        transport.release.set()
        try:
            assert lock.held.wait(5)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                child = os.fork()
            if child == 0:  # pragma: no cover - runs in the forked child
                # A child that inherited the lock held never returns from emit.
                signal.signal(signal.SIGALRM, signal.SIG_DFL)
                signal.alarm(5)
                try:
                    sent = run.message("user", "after the fork")
                    sdk.flush(2)
                    os._exit(0 if sent in {e["event_id"] for e in transport.events} else 1)
                finally:
                    os._exit(2)
        finally:
            lock.resume.set()
        _, status = os.waitpid(child, 0)
    with pytest.raises(CaptureIncomplete):
        sdk.close()
    assert os.waitstatus_to_exitcode(status) == 0, "-14: emit hung; 1: event not sent; 2: emit raised"


def test_redaction_keeps_token_counts_in_model_usage() -> None:
    transport = RecordingTransport()
    with client(transport, redaction=RedactionPolicy(allow=("/response", "/usage"))) as sdk:
        with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            run.emit("model.completed", {
                "model": "m", "response": {}, "usage": {"input_tokens": 12, "output_tokens": 34},
            })
    completed = next(e["payload"] for e in transport.events if e["type"] == "model.completed")
    assert completed["usage"] == {"input_tokens": 12, "output_tokens": 34}
    assert completed["redactions"] == []
    assert completed["replay_safe"] is True
    assert_contract(transport.events)


def test_redaction_scrubs_credential_keys_but_not_token_limits() -> None:
    payload = RedactionPolicy(allow=("/request",)).apply("model.requested", {
        "model": "m",
        "request": {"max_tokens": 256, "tokenizer": "x", "access_token": "s", "api_key": "k"},
    })
    assert payload["request"] == {
        "max_tokens": 256, "tokenizer": "x", "access_token": "[REDACTED]", "api_key": "[REDACTED]",
    }
    assert payload["redactions"] == ["/request/access_token", "/request/api_key"]
    assert payload["replay_safe"] is False


@pytest.mark.parametrize("key", [
    "secretary", "cookie_banner_shown", "passwordless", "max_output_tokens", "prompt_token_count",
    "candidates_token_count", "tokens", "token_count", "keyboard", "sort_key", "monkey",
    "authorizations_count", "secret_santa_enabled", "password_policy", "", "value", "_-",
])
def test_redaction_keeps_keys_that_only_contain_credential_words(key: str) -> None:
    payload = RedactionPolicy(allow=("/request",)).apply(
        "model.requested", {"model": "m", "request": {key: "visible"}},
    )
    assert payload["request"] == {key: "visible"}
    assert payload["redactions"] == []


@pytest.mark.parametrize("key", [
    "authorization", "Authorization", "cookie", "set-cookie", "Set-Cookie", "session_cookie",
    "password", "db_password", "passwd", "passphrase", "secret", "client_secret", "token",
    "access_token", "refresh_token", "id_token", "accessToken", "bearer", "auth", "x-auth",
    "api_key", "api-key", "apiKey", "apikey", "x_api_key", "X-API-Key", "credential",
    "credentials", "aws_credentials", "private_key", "secret_key", "session_key", "access_key",
    "signing_key", "encryption_key", "password_value", "token_value", "secret_header",
])
def test_redaction_scrubs_credential_keys(key: str) -> None:
    payload = RedactionPolicy(allow=("/request",)).apply(
        "model.requested", {"model": "m", "request": {key: "visible"}},
    )
    assert payload["request"] == {key: "[REDACTED]"}
    assert payload["redactions"] == ["/request/" + key]


@pytest.mark.parametrize("key", [
    # A credential word followed by another word: the server redacts these and so did the old SDK rule.
    "password_confirmation", "client_secret_jwt", "GITHUB_TOKEN_ENTERPRISE", "private_key_pem",
    "secret_b64", "token_secret_value", "auth_header_raw", "api_key_id", "cookie_jar",
    "passwordConfirmation", "accessTokenEncrypted",
    # Numbered suffixes: the credential word is glued to a digit.
    "apiKey2", "new_password1", "token1", "secret2", "API_KEY_2", "client_secret_v2", "Token3Value",
])
def test_redaction_scrubs_keys_with_a_credential_word_anywhere(key: str) -> None:
    payload = RedactionPolicy(allow=("/request",)).apply(
        "model.requested", {"model": "m", "request": {key: "hunter2"}},
    )
    assert payload["request"] == {key: "[REDACTED]"}
    assert payload["redactions"] == ["/request/" + key]


@pytest.mark.parametrize("key", [
    "input_tokens", "output_tokens", "max_tokens", "total_tokens", "cached_tokens",
    "max_output_tokens", "prompt_token_count", "candidates_token_count", "total_token_count",
    "token_count", "token_limit", "tokenCount", "promptTokenCount", "token_budget",
    "auth_enabled", "password_required", "cookie_banner_shown", "token_count2",
])
def test_redaction_keeps_token_counts_and_credential_metadata(key: str) -> None:
    payload = RedactionPolicy(allow=("/request",)).apply(
        "model.requested", {"model": "m", "request": {key: 7}},
    )
    assert payload["request"] == {key: 7}
    assert payload["redactions"] == []


@pytest.mark.parametrize("key", [
    "api_keys", "apiKeys", "access_tokens", "refresh_tokens", "client_secrets", "secrets",
    "passwords", "cookies", "auth_tokens", "accessTokens", "private_keys", "set_cookies",
    "github_tokens2", "passphrases", "tokens_secret", "budget_access_tokens", "h_tokens",
    "ephemeral_1h_access_tokens", "5m_refresh_tokens", "thinking_auth_tokens",
    "ephemeral_tokens", "ephemeralTokens", "cached_ephemeral_tokens", "ephemeral_token",
    "remaining_ephemeral_tokens", "ephemeral_input_tokens", "ephemeral_5m_tokens",
    "ephemeral_5m_output_tokens", "cache_ephemeral_5m_input_tokens", "1p_tokens", "max_5m_tokens",
    "max_thinking_tokens", "budget_access_tokens2", "ephemeral_5x_input_tokens",
])
def test_redaction_scrubs_plural_credential_keys(key: str) -> None:
    payload = RedactionPolicy(allow=("/request",)).apply(
        "model.requested", {"model": "m", "request": {key: ["hunter2"]}},
    )
    assert payload["request"] == {key: "[REDACTED]"}
    assert payload["redactions"] == ["/request/" + key]


@pytest.mark.parametrize("key", [
    "tokens", "max_tokens", "input_tokens", "output_tokens", "total_tokens", "prompt_tokens",
    "completion_tokens", "reasoning_tokens", "cached_tokens", "cache_read_input_tokens",
    "cache_creation_input_tokens", "maxTokens", "max_output_tokens", "max_completion_tokens",
    "output_tokens_details", "budget_tokens", "thinking_tokens", "ephemeral_5m_input_tokens",
    "ephemeral_1h_input_tokens", "budgetTokens", "thinkingTokens", "ephemeral5mInputTokens",
    "ephemeral_30s_input_tokens",
])
def test_redaction_keeps_plural_token_usage_keys(key: str) -> None:
    payload = RedactionPolicy(allow=("/request",)).apply(
        "model.requested", {"model": "m", "request": {key: 7}},
    )
    assert payload["request"] == {key: 7}
    assert payload["redactions"] == []


@pytest.mark.parametrize("key", [
    "thinking_tokens_value", "budget_tokens_used", "ephemeral_5m_input_tokens_value",
    "max_tokens_jwt", "input_tokens_value",
])
def test_redaction_keeps_usage_keys_followed_by_non_credential_words(key: str) -> None:
    """Only the words before `tokens` are matched exactly; later words that name no credential are kept."""
    payload = RedactionPolicy(allow=("/request",)).apply(
        "model.requested", {"model": "m", "request": {key: 7}},
    )
    assert payload["request"] == {key: 7}
    assert payload["redactions"] == []


def test_redaction_keeps_claude_code_usage_and_thinking_budget() -> None:
    """Claude Code sends a thinking budget and reports cache usage by lifetime.

    Redacting these counts made every Claude Agent SDK capture replay-ineligible.
    """
    policy = RedactionPolicy(allow=("/request", "/state", "/label"))
    request = policy.apply("model.requested", {"model": "m", "request": {
        "thinking": {"type": "enabled", "budget_tokens": 31999}, "max_tokens": 32000}})
    assert request["request"]["thinking"] == {"type": "enabled", "budget_tokens": 31999}
    state = {"usage": {"cache_creation": {"ephemeral_1h_input_tokens": 0, "ephemeral_5m_input_tokens": 4},
                       "output_tokens_details": {"thinking_tokens": 2}}}
    checkpoint = policy.apply("state.checkpoint", {"label": "l", "state": state})
    assert checkpoint["state"] == state
    assert request["redactions"] == checkpoint["redactions"] == []
    assert request["replay_safe"] is checkpoint["replay_safe"] is True


class FailingOnceTransport(RecordingTransport):
    """Raises an error outside the CaptureError hierarchy on the first batch."""

    def __init__(self, error: BaseException) -> None:
        super().__init__()
        self.error: BaseException | None = error

    def post(self, path: str, body: bytes, idempotency_key: str, timeout: float) -> Response:
        if self.error is not None and path.endswith("events:batch"):
            error, self.error = self.error, None
            self.calls.append((path, body, idempotency_key, timeout))
            raise error
        return super().post(path, body, idempotency_key, timeout)


def _types_after_first_batch(transport: RecordingTransport) -> list[str]:
    return [e["type"] for _, body, _, _ in transport.calls[1:] for e in json.loads(body)["events"]]


def test_unexpected_transport_error_costs_one_batch_and_export_continues() -> None:
    transport = FailingOnceTransport(ConnectionResetError("reset by peer"))
    sdk = client(transport)
    with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
        with pytest.raises(CaptureIncomplete):
            sdk.flush(5)
        assert sdk.status.failed_batches == 1
        assert sdk.status.incomplete
        run.message("user", "later")
    with pytest.raises(CaptureIncomplete):
        sdk.flush(5)
    sdk_status = sdk.status
    with pytest.raises(CaptureIncomplete):
        sdk.close()
    assert sdk_status.failed_batches == 1
    assert sdk_status.buffered_events == 0
    assert _types_after_first_batch(transport) == ["capture.gap", "message.created", "run.completed"]


def test_unparseable_acknowledgement_is_a_failed_batch_and_export_continues() -> None:
    transport = RecordingTransport()
    transport.responses = [Response(200, {}, b"[" * 60000)]
    sdk = client(transport)
    with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
        with pytest.raises(CaptureIncomplete):
            sdk.flush(5)
        assert sdk.status.incomplete
        assert sdk.status.failed_batches == 1
        run.message("user", "later")
    with pytest.raises(CaptureIncomplete):
        sdk.close()
    assert sdk.status.failed_batches == 1
    assert _types_after_first_batch(transport) == ["capture.gap", "message.created", "run.completed"]


def test_deeply_nested_acknowledgement_is_a_capture_error() -> None:
    from anvil._transport import acknowledged
    with pytest.raises(CaptureError, match="invalid event batch acknowledgement"):
        acknowledged(Response(200, {}, b"[" * 60000), 1)


def test_keys_with_a_glued_credential_word_are_scrubbed_as_the_server_does() -> None:
    policy = RedactionPolicy(allow=("/state",))
    state = {"PGPASSWORD": "pg-canary-1", "MYSQL_PWD": "my-canary-2", "accesstoken": "at-canary-3", "HOME": "/home/me"}
    result = policy.apply("state.checkpoint", {"state": state})
    assert result["state"] == {"PGPASSWORD": "[REDACTED]", "MYSQL_PWD": "[REDACTED]",
                               "accesstoken": "[REDACTED]", "HOME": "/home/me"}
    assert result["redactions"] == ["/state/MYSQL_PWD", "/state/PGPASSWORD", "/state/accesstoken"]
    assert result["replay_safe"] is False


def test_keys_that_only_contain_a_credential_word_are_kept() -> None:
    state = {"tokenizer": "bpe", "maxtokens": 5, "secretariat": "a", "passwordless": True, "PWD": "/tmp",
             "pgpassword_count": 2}
    result = RedactionPolicy(allow=("/state",)).apply("state.checkpoint", {"state": state})
    assert result["state"] == state
    assert result["redactions"] == []


def test_a_glued_credential_key_never_reaches_the_wire() -> None:
    transport = RecordingTransport()
    with client(transport, redaction=RedactionPolicy(allow=("/state",))) as sdk:
        with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            run.checkpoint({"GITHUBTOKEN": "gh-canary-4"})
    assert b"gh-canary-4" not in b"".join(call[1] for call in transport.calls)


@pytest.mark.parametrize("content", [
    "DB_PASSWORD=hunter2", "access_token=abc123def", "client_secret: abc123def",
    "export GITHUB_TOKEN=abc123def", "passwd=hunter2",
])
def test_inline_assignments_to_a_prefixed_credential_name_are_scrubbed(content) -> None:
    result = RedactionPolicy(allow=("/content",)).apply("message.created", {"role": "user", "content": content})
    assert "hunter2" not in result["content"] and "abc123def" not in result["content"]
    assert "[REDACTED]" in result["content"]
    assert result["redactions"] == ["/content"]


def test_inline_assignments_to_names_that_only_contain_a_credential_word_are_kept() -> None:
    content = "tokenizer=bpe max_tokens=256 password_policy=strict"
    result = RedactionPolicy(allow=("/content",)).apply("message.created", {"role": "user", "content": content})
    assert result["content"] == content
    assert result["redactions"] == []


def test_prefixed_inline_assignments_never_reach_the_wire() -> None:
    transport = RecordingTransport()
    with client(transport, redaction=RedactionPolicy(allow=("/content",))) as sdk:
        with sdk.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            run.message("tool", "DB_PASSWORD=hunter2 access_token=abc123def")
    wire = b"".join(call[1] for call in transport.calls)
    assert b"hunter2" not in wire and b"abc123def" not in wire


NAMED_CREDENTIAL_ASSIGNMENTS = [
    ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG", "wJalrXUtnFEMI"),
    ("secret_key=abc123def", "abc123def"),
    ("password_hash=$2b$12$xyz", "$2b$12$xyz"),
    ("auth=abcdef123", "abcdef123"),
]


def _scrub_content(content: str) -> dict:
    return RedactionPolicy(allow=("/content",)).apply("message.created", {"role": "user", "content": content})


@pytest.mark.parametrize(("content", "value"), NAMED_CREDENTIAL_ASSIGNMENTS)
def test_inline_assignments_to_a_name_that_continues_past_the_credential_word_are_scrubbed(content, value) -> None:
    result = _scrub_content(f"env {content} done")
    assert result["content"] == "env [REDACTED] done"
    assert result["redactions"] == ["/content"]


def test_inline_assignments_to_credential_metadata_names_are_kept() -> None:
    content = "token_count=123456 max_tokens=256000 password_policy=strict auth_enabled: true"
    result = _scrub_content(content)
    assert result["content"] == content
    assert result["redactions"] == []


def test_an_inline_assignment_inside_a_scrubbed_value_is_scrubbed_once() -> None:
    assert _scrub_content("auth=x:secret_key=y tail")["content"] == "[REDACTED] tail"


def test_an_inline_credential_name_without_a_value_is_kept() -> None:
    content = "auth= , secret_key=abc123def;token_count=3 password_hash:"
    assert _scrub_content(content)["content"] == "auth= , [REDACTED];token_count=3 password_hash:"


def test_a_key_holding_a_named_credential_assignment_is_dropped() -> None:
    state = {"auth=abcdef123": 1, "token_count=3": 2}
    result = RedactionPolicy(allow=("/state",)).apply("state.checkpoint", {"state": state})
    assert result["state"] == {"token_count=3": 2}
    assert result["redactions"] == ["/state"]


def _generated_assignments():
    """`name=value` and `name: value` strings over a vocabulary of credential words, the
    words the server pairs with them, glued prefixes and ordinary words, in several
    spellings. Metadata words (`count`, `policy`, `enabled`) are left out: a name ending
    in one is the SDK's one deliberate narrowing (`_is_credential_key`)."""
    import random

    words = [
        "auth", "authorization", "token", "tokens", "secret", "password", "passwd", "passphrase",
        "credential", "credentials", "cookie", "apikey", "bearer", "api", "key", "private", "session",
        "access", "signing", "encryption", "set", "mysql", "pwd", "aws", "db", "client", "hash", "id",
        "value", "user", "oauth", "monkey", "sort", "tokenizer", "pgpassword", "githubtoken", "x2",
    ]
    joins = ("_", "-", ".", "")
    spell = (str.lower, str.upper, str.title)
    values = ("abc123def", "wJalrXUtnFEMI/K7MDENG", "$2b$12$xyz")
    names = {s(w) for w in words for s in spell}
    for first in words:
        for second in words:
            for join in joins:
                names.update(s(first) + join + s(second) for s in spell)
    rng = random.Random(588)
    for _ in range(4000):
        join = rng.choice(joins)
        names.add(join.join(rng.choice(spell)(rng.choice(words)) for _ in range(3)))
    for index, name in enumerate(sorted(names)):
        yield f"{name}{('=', ': ')[index % 2]}{values[index % 3]}"


def test_every_inline_assignment_the_server_scrubs_the_sdk_scrubs() -> None:
    from anvil_schema.capture_policy import _redact_values

    policy = RedactionPolicy(allow=("/content",))
    scrubbed_by_server = 0
    missed = []
    for content in _generated_assignments():
        if _redact_values(content) == content:
            continue
        scrubbed_by_server += 1
        if policy.apply("message.created", {"role": "user", "content": content})["content"] == content:
            missed.append(content)
    assert scrubbed_by_server > 10_000
    assert missed == []


@pytest.mark.parametrize("unit", ["a", "a=", "a: ", "auth=", "auth=x ", "secret_key_", "tokens_", "-:"])
def test_inline_assignment_scrubbing_takes_linear_time(unit) -> None:
    from linear_time import assert_linear_time, repeated

    policy = RedactionPolicy(allow=("/content",))
    assert_linear_time(lambda text: policy.apply("message.created", {"role": "user", "content": text}),
                       repeated("", unit, "=abcdef"))


# Each value is made of secret words found nowhere else in the strings below, so a
# secret word left in the server's output is one the server failed to scrub.
SECRET_WORDS = ("Qx7hzW", "Kp4vnR", "Ty9mbL", "Jc2wsD", "Vb5rqN")
PAIR_VALUES = (
    "Qx7hzW1Kp4vnR",
    '"Qx7hzW Kp4vnR Ty9mbL"',
    "'Qx7hzW Kp4vnR Ty9mbL'",
    '"Qx7hzW Kp4vnR"',
    "Basic UXg3aHpXOkty",
    "Basic Qx7hzWKp4vnR==",
    "Token Qx7hzWKp4vnR",
    "Qx7hzWKp4vnR, Ty9mbLJc2wsD",
    '"Qx7hzW",Vb5rqN=Ty9mbLJc2wsD',
)
PAIR_NAMES = (
    "Authorization", "Proxy-Authorization", "AUTHORIZATION", "auth", "password_hash", "secret_key",
    "AWS_SECRET_ACCESS_KEY", "client_secret", "DB_PASSWORD", "access_token", "api_key", "apiKey",
    "private_key", "Set-Cookie", "credentials", "x_auth_header", "authToken", "passphrase",
    "token_count", "password_policy", "max_tokens", "auth_enabled", "tokenizer", "user", "env",
)
PAIR_PATTERNS = ((), (r"(?i)password",), (r"auth",), (r"SECRET_ACC",), (r"_",), (r"=",))


def _pair_strings():
    for name in PAIR_NAMES:
        for value in PAIR_VALUES:
            for separator in ("=", ": ", " = "):
                for context in ("{}", "log {} end", "env: {}", "x.sk-{}"):
                    yield context.format(f"{name}{separator}{value}")


def _left_by_the_pair(content: str, patterns: tuple[str, ...]) -> list[str]:
    """The secret words the server alone scrubs from `content` that survive the SDK
    and then the server."""
    from anvil_schema.capture_policy import _redact_values

    sent = RedactionPolicy(allow=("/content",), patterns=patterns).apply(
        "message.created", {"role": "user", "content": content})["content"]
    alone, stored = _redact_values(content), _redact_values(sent)
    return [word for word in SECRET_WORDS if word in content and word not in alone and word in stored]


def test_the_server_never_stores_from_the_sdk_what_it_would_scrub_on_its_own() -> None:
    from anvil_schema.capture_policy import _redact_values

    checked = 0
    leaks = []
    for content in _pair_strings():
        if _redact_values(content) == content:
            continue
        for patterns in PAIR_PATTERNS:
            checked += 1
            if left := _left_by_the_pair(content, patterns):
                leaks.append((content, patterns, left))
    assert checked > 9_000
    assert leaks == []


@pytest.mark.parametrize(("content", "patterns", "secret"), [
    ("Authorization: Basic dXNlcjpwYXNz", (), ["dXNlcjpwYXNz"]),
    ("Proxy-Authorization: Basic dXNlcjpwYXNz", (), ["dXNlcjpwYXNz"]),
    ('password_hash="correct horse battery staple"', (), ["correct", "horse", "battery", "staple"]),
    ("secret_key: 'abc def ghi'", (), ["abc", "def", "ghi"]),
    ('client_secret="correct horse battery staple"', (), ["correct", "horse", "battery", "staple"]),
    ("password_hash=$2b$12$xyzxyz", (r"(?i)password",), ["xyzxyz"]),
    ("auth=abcdef123", (r"auth",), ["abcdef123"]),
    ("x.sk-secret_key=abcdef123", (), ["abcdef123"]),
])
def test_the_sdk_sends_no_credential_the_server_would_scrub(content, patterns, secret) -> None:
    from anvil_schema.capture_policy import _redact_values

    assert [word for word in secret if word in _redact_values(content)] == []
    result = RedactionPolicy(allow=("/content",), patterns=patterns).apply(
        "message.created", {"role": "user", "content": content})
    assert [word for word in secret if word in result["content"]] == []
    assert result["redactions"] == ["/content"]


@pytest.mark.parametrize(("content", "pattern", "secret"), [
    ("Authorization: AcmeHMAC keyid=K1abc,sig=9f8e7d6c5b4a", r"AcmeHMAC keyid=\w+,sig=\w+",
     ["K1abc", "9f8e7d6c5b4a"]),
    ("secret_key: ACME-1111 2222 3333", r"ACME-\d{4} \d{4} \d{4}", ["1111", "2222", "3333"]),
    ("secret_key=CUST-AAAA1111,BBBB2222", r"CUST-\w+,\w+", ["AAAA1111", "BBBB2222"]),
    ("dsn postgres://bob:hunter2@db-payroll.internal:5432/payroll", r"postgres://[\w:@./-]+",
     ["bob", "hunter2", "db-payroll", "5432"]),
    ('password="pin 4321" acct 4111111111111111', r'password="[a-z0-9 ]+" acct \d{16}',
     ["4321", "acct", "4111111111111111"]),
])
def test_a_custom_pattern_removes_all_it_matches_in_the_original_string(content, pattern, secret) -> None:
    from anvil_schema.capture_policy import _redact_values

    result = RedactionPolicy(allow=("/content",), patterns=(pattern,)).apply(
        "message.created", {"role": "user", "content": content})
    assert [word for word in secret if word in result["content"]] == []
    assert [word for word in secret if word in _redact_values(result["content"])] == []
    assert result["redactions"] == ["/content"]


def test_every_custom_match_in_a_pair_string_is_removed() -> None:
    patterns = ((r"Qx7hzW\S*(?: \S+)?",), (r"(?i)basic \S+",), (r"Kp4vnR.{0,12}",), (r"\w+[:=] ?\S+ \S+",))
    checked = 0
    left = []
    for content in _pair_strings():
        for pattern_set in patterns:
            matched = [word for match in re.finditer(pattern_set[0], content)
                       for word in SECRET_WORDS if word in match[0]]
            if not matched:
                continue
            checked += 1
            sent = RedactionPolicy(allow=("/content",), patterns=pattern_set).apply(
                "message.created", {"role": "user", "content": content})["content"]
            if kept := [word for word in matched if word in sent]:
                left.append((content, pattern_set, kept))
    assert checked > 5_000
    assert left == []


def test_a_custom_pattern_that_matches_no_text_changes_nothing() -> None:
    result = RedactionPolicy(allow=("/content",), patterns=(r"(?:sk_live_\w+)?",)).apply(
        "message.created", {"role": "user", "content": "plain words"})
    assert result["content"] == "plain words"
    assert result["redactions"] == []
