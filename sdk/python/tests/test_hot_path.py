"""The capture hot path does its expensive preparation once, not once per call.

These tests pin the optimisations behind the SDK hot-path target (issue #473)
by counting calls, never by timing, so they are stable on any machine. They
also pin that the cheaper checks keep the guarantees: every event is still
checked against the frozen schema with the same verdict, and an event the
schema refuses consumes no sequence number.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest

from anvil import AnvilClient, CaptureError, RedactionPolicy, Response
from anvil import _redaction
from anvil._types import uuid7
from anvil_schema import ValidationError, validate
from anvil_schema import _validator

EVENTS = Path(__file__).resolve().parents[3] / "fixtures/schema/v1/event"


class Acknowledge:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def post(self, path: str, body: bytes, idempotency_key: str, timeout: float) -> Response:
        events = json.loads(body)["events"]
        self.events.extend(events)
        return Response(200, {}, json.dumps({"accepted": len(events), "duplicates": 0}).encode())


def capture(calls: int, policy: RedactionPolicy = RedactionPolicy()) -> list[dict]:
    transport = Acknowledge()
    with AnvilClient(transport=transport, redaction=policy) as client:
        with client.run("hot-path", run_id=uuid7(), stream_id=uuid7()) as run:
            for index in range(calls):
                run.model_chunk(index, {"text": "token"})
                run.tool_completed("search", {"query": f"q{index}"}, {"text": "result"})
        client.flush(5)
    return transport.events


def test_capture_never_runs_the_full_one_of_event_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    # The top-level event schema is a oneOf over all fourteen event types, so
    # checking one event against it validates the event fourteen times over.
    built: list[str] = []
    original = _validator._validator

    def counting(schema: str):
        built.append(schema)
        return original(schema)

    monkeypatch.setattr(_validator, "_validator", counting)
    events = capture(50)
    assert len(events) == 102
    assert built == []


def test_each_event_type_schema_is_prepared_once() -> None:
    capture(5)
    before = _validator._event_validators.cache_info()
    capture(50)
    after = _validator._event_validators.cache_info()
    assert after.misses == before.misses
    assert after.hits - before.hits >= 102


def test_schema_patterns_are_translated_once(monkeypatch: pytest.MonkeyPatch) -> None:
    capture(2)
    translated: list[str] = []
    original = _validator.ecmascript_pattern

    def counting(pattern: str) -> str:
        translated.append(pattern)
        return original(pattern)

    monkeypatch.setattr(_validator, "ecmascript_pattern", counting)
    capture(50)
    validate("event", (EVENTS / "tool-completed.valid.json").read_bytes())
    assert translated == []


def test_redaction_patterns_compile_once_per_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    policy = RedactionPolicy(allow=("/arguments", "/result"), patterns=(r"internal-\d+",))
    compiled: list[object] = []
    original = re.compile

    def counting(pattern, flags=0):  # noqa: ANN001 (re.compile signature)
        compiled.append(pattern)
        return original(pattern, flags)

    monkeypatch.setattr(_redaction.re, "compile", counting)
    for index in range(50):
        policy.apply("tool.completed", {"tool_name": "t", "arguments": {"q": f"internal-{index}"},
                                        "result": "Bearer abc"})
    assert compiled == []


def test_compiled_redaction_still_scrubs_with_policy_patterns() -> None:
    policy = RedactionPolicy(allow=("/arguments", "/result"), patterns=(r"internal-\d+",))
    cleaned = policy.apply("tool.completed", {
        "tool_name": "t", "arguments": {"q": "see internal-42", "sk-live": 1},
        "result": "Bearer abc.def and api_key=xyz"})
    assert cleaned["arguments"] == {"q": "see [REDACTED]"}
    assert cleaned["result"] == "[REDACTED] and [REDACTED]"
    assert cleaned["redactions"] == ["/arguments", "/arguments/q", "/result"]
    assert policy == RedactionPolicy(allow=("/arguments", "/result"), patterns=(r"internal-\d+",))
    assert "compiled" not in repr(policy)


def _variants(document: dict) -> list[object]:
    """The fixture and mutations of it that each break one rule of the schema."""
    variants: list[object] = [document, [], "event", None, {}, document | {"type": "no.such.type"},
                              document | {"type": ["model.chunk"]}, document | {"extra": 1}]
    for key, value in document.items():
        variants.append({k: v for k, v in document.items() if k != key})
        for replacement in ("", "x", -1, 1.5, True, None, [], {}, value + "\n" if isinstance(value, str) else 0):
            variants.append(document | {key: replacement})
    payload = document.get("payload")
    if isinstance(payload, dict):
        for key in payload:
            variants.append(document | {"payload": {k: v for k, v in payload.items() if k != key}})
            for replacement in ("", -1, None, [], ["/a", "/a"], ["bad"], {}):
                variants.append(document | {"payload": payload | {key: replacement}})
        variants.append(document | {"payload": payload | {"unknown": 1}})
    return variants


@pytest.mark.parametrize("path", sorted(EVENTS.glob("*.json")), ids=lambda path: path.name)
def test_the_event_check_gives_the_full_schema_verdict(path: Path) -> None:
    document = json.loads(path.read_bytes())
    for variant in _variants(document):
        snapshot = copy.deepcopy(variant)
        try:
            validate("event", json.dumps(variant))
            expected = True
        except ValidationError:
            expected = False
        try:
            _validator.validate_event(variant)
            actual = True
        except ValidationError:
            actual = False
        assert actual is expected, variant
        assert variant == snapshot


def test_every_event_type_has_a_prepared_schema() -> None:
    root = json.loads((Path(_validator._SCHEMA_DIR) / "event.schema.json").read_bytes())
    types = {branch["properties"]["type"]["const"] for branch in root["$defs"].values()
             if "type" in branch.get("properties", {}) and "const" in branch["properties"]["type"]}
    assert set(_validator._event_validators()) == types
    assert len(types) == len(root["oneOf"]) == 14


def test_a_refused_event_consumes_no_sequence_number() -> None:
    transport = Acknowledge()
    with AnvilClient(transport=transport) as client:
        with client.run("hot-path", run_id=uuid7(), stream_id=uuid7()) as run:
            run.model_chunk(0, "a")
            with pytest.raises(CaptureError, match="frozen event schema"):
                run.model_chunk(-1, "b")
            with pytest.raises(CaptureError, match="frozen event schema"):
                run.tool_completed("", {}, {})
            run.model_chunk(1, "c")
        client.flush(5)
    assert [event["sequence"] for event in transport.events] == [0, 1, 2, 3]
    assert [event["type"] for event in transport.events] == [
        "run.started", "model.chunk", "model.chunk", "run.completed"]
    for event in transport.events:
        validate("event", json.dumps(event))
