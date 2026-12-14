import json

import pytest

pytest.importorskip("opentelemetry.sdk.trace")

from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from anvil.otel import map_span


class AnvilCorrelation(SpanProcessor):
    def __init__(self):
        self.records = []

    def on_end(self, span):
        self.records.append(map_span(span))


def test_real_sdk_nested_spans_correlate_beside_existing_instrumentation():
    existing = InMemorySpanExporter()
    anvil = AnvilCorrelation()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(existing))
    provider.add_span_processor(anvil)
    tracer = provider.get_tracer("test")
    with tracer.start_as_current_span("agent") as agent:
        with tracer.start_as_current_span("model", attributes={
                "gen_ai.operation.name": "chat", "gen_ai.system": "test"}):
            pass
    provider.shutdown()

    model, exported_agent = existing.get_finished_spans()
    assert [s.name for s in existing.get_finished_spans()] == ["model", "agent"]
    assert dict(model.attributes) == {"gen_ai.operation.name": "chat", "gen_ai.system": "test"}
    assert model.parent.span_id == exported_agent.get_span_context().span_id

    child, parent = anvil.records
    agent_context = agent.get_span_context()
    assert parent["trace_id"] == child["trace_id"] == f"{agent_context.trace_id:032x}"
    assert parent["span_id"] == f"{agent_context.span_id:016x}"
    assert parent["parent_span_id"] is None
    assert child["parent_span_id"] == parent["span_id"]
    assert (child["name"], child["operation"], child["system"]) == ("model", "chat", "test")
    for record in anvil.records:
        assert record["replay_safe"] is False
        assert record["replay_eligibility"] == "ineligible"

    assert [map_span(json.loads(s.to_json())) for s in existing.get_finished_spans()] == anvil.records
