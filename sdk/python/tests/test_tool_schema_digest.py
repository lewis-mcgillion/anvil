"""The one definition of an MCP tool's schema digest, and the RFC 8785 form it hashes."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from anvil_schema.canonical import CanonicalizationError, canonical_bytes, canonicalize, tool_schema_digest

ROOT = Path(__file__).resolve().parents[3]
INVENTORY = {"type": "object", "properties": {"sku": {"type": "string"}}, "required": ["sku"]}


def test_digest_is_sha256_of_the_canonical_input_schema():
    canonical = b'{"properties":{"sku":{"type":"string"}},"required":["sku"],"type":"object"}'
    assert canonical_bytes(INVENTORY) == canonical
    assert tool_schema_digest(INVENTORY) == hashlib.sha256(canonical).hexdigest()
    # Pinned: the value recordings and fixture servers already hold for this schema.
    assert tool_schema_digest(INVENTORY) == "1459108cfced0432a0f8f2e63a11717a31e2a90891d45e3f3cccb3e7043c9bee"


def test_digest_ignores_key_order_and_whitespace_but_not_content():
    reordered = json.loads('{ "required": ["sku"],  "type": "object", "properties": {"sku": {"type": "string"}} }')
    assert tool_schema_digest(reordered) == tool_schema_digest(INVENTORY)
    changed = {**INVENTORY, "additionalProperties": False}
    assert tool_schema_digest(changed) != tool_schema_digest(INVENTORY)
    assert tool_schema_digest({**INVENTORY, "required": []}) != tool_schema_digest(INVENTORY)


def test_digest_is_lowercase_hex_as_the_event_schema_requires():
    digest = tool_schema_digest(INVENTORY)
    assert len(digest) == 64 and digest == digest.lower() and int(digest, 16) >= 0


@pytest.mark.parametrize("schema", [[], "object", None, 1])
def test_digest_requires_a_schema_object(schema):
    with pytest.raises(TypeError):
        tool_schema_digest(schema)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 2**53, {1: "x"}, "\ud800"])
def test_a_schema_without_a_canonical_form_has_no_digest(value):
    with pytest.raises(CanonicalizationError):
        tool_schema_digest({"type": "object", "default": value})


def test_cyclic_schema_has_no_digest():
    schema: dict = {"type": "object"}
    schema["self"] = schema
    with pytest.raises(CanonicalizationError):
        tool_schema_digest(schema)


def test_canonical_form_matches_the_shared_rfc8785_vectors():
    vectors = json.loads((ROOT / "fixtures" / "divergence" / "canonical-v1.json").read_text())
    assert vectors
    for vector in vectors:
        assert canonicalize(vector["value"]) == vector["canonical"], vector["name"]
