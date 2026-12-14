"""Map OpenTelemetry spans to replay-ineligible Anvil correlation records."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_INVALID_IDENTITY = "Invalid OpenTelemetry trace or span identity"


def _identity(value: Any, width: int) -> str:
    match = isinstance(value, str) and re.fullmatch(rf"(?:0x)?([0-9a-f]{{{width}}})", value)
    if not match or not match[1].strip("0"):
        raise ValueError(_INVALID_IDENTITY)
    return match[1]


def _hex(value: Any, width: int) -> str:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(_INVALID_IDENTITY)
    return f"{value:0{width}x}"


def _readable_span(span: Any) -> dict[str, Any]:
    get_span_context = getattr(span, "get_span_context", None)
    if not callable(get_span_context):
        raise ValueError("Invalid span")
    context = get_span_context()
    parent = getattr(span, "parent", None)
    return {
        "trace_id": _hex(getattr(context, "trace_id", None), 32),
        "span_id": _hex(getattr(context, "span_id", None), 16),
        "parent_span_id": None if parent is None else _hex(getattr(parent, "span_id", None), 16),
        "name": getattr(span, "name", None),
        "attributes": getattr(span, "attributes", None) or {},
    }


def map_span(span: Mapping[str, Any] | Any) -> dict[str, Any]:
    """Preserve trace topology without claiming that OTEL spans are replay evidence.

    Accepts an exported span dictionary (including ``ReadableSpan.to_json()``
    output) or an object shaped like the SDK's ``ReadableSpan``.
    """
    if span is None:
        raise ValueError("Invalid span")
    if not isinstance(span, Mapping):
        span = _readable_span(span)
    context = span.get("context", span)
    if not isinstance(context, Mapping):
        raise ValueError("Invalid span context")
    parent = span.get("parent_span_id", span.get("parent_id"))
    if parent is None and span.get("parent") is not None:
        if not isinstance(span["parent"], Mapping):
            raise ValueError("Invalid parent span")
        parent = span["parent"].get("span_id")
    trace_id = _identity(context.get("trace_id"), 32)
    span_id = _identity(context.get("span_id"), 16)
    parent = None if parent is None else _identity(parent, 16)
    attributes = span.get("attributes", {})
    if not isinstance(attributes, Mapping):
        raise ValueError("Invalid span attributes")
    return {
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_span_id": parent,
        "name": span.get("name"),
        "operation": attributes.get("gen_ai.operation.name"),
        "system": attributes.get("gen_ai.system"),
        "replay_safe": False,
        "replay_eligibility": "ineligible",
    }
