"""The Python validator agrees with Ajv on inputs where Python's defaults differ.

``json.loads`` accepts ``NaN`` and ``Infinity``, and Python's ``$`` matches
before a trailing newline. JSON.parse and ECMAScript patterns accept neither.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from anvil_schema import ValidationError, validate
from anvil_schema._validator import ecmascript_pattern

EVENT = Path(__file__).resolve().parents[3] / "fixtures/schema/v1/event/tool-completed.valid.json"
ARTIFACT = Path(__file__).resolve().parents[3] / "fixtures/schema/v1/artifact/artifact.valid.json"


def event(**changes: object) -> dict:
    return json.loads(EVENT.read_bytes()) | changes


class TestTrailingNewlines:
    @pytest.mark.parametrize("field", ["trace_id", "span_id", "event_id", "run_id", "occurred_at"])
    def test_an_anchored_pattern_rejects_a_trailing_newline(self, field: str) -> None:
        document = event()
        document[field] += "\n"
        with pytest.raises(ValidationError, match="does not match"):
            validate("event", json.dumps(document))

    def test_the_unchanged_document_is_still_valid(self) -> None:
        validate("event", json.dumps(event()))

    def test_a_negated_pattern_still_applies(self) -> None:
        artifact = json.loads(ARTIFACT.read_bytes())
        validate("artifact", json.dumps(artifact | {"name": "report\n.txt"}))
        with pytest.raises(ValidationError):
            validate("artifact", json.dumps(artifact | {"name": ".hidden"}))


class TestNonFiniteNumbers:
    @pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
    def test_a_non_standard_literal_is_invalid_json(self, literal: str) -> None:
        text = json.dumps(event()).replace('"available": true', f'"available": {literal}')
        assert literal in text
        with pytest.raises(ValidationError, match=f"invalid JSON: {literal} is not valid JSON"):
            validate("event", text)
        with pytest.raises(ValidationError, match="invalid JSON"):
            validate("event", text.encode())


class TestEcmascriptPattern:
    @pytest.mark.parametrize(("pattern", "translated"), [
        ("^a$", r"^a\Z"),
        ("^a$|^$", r"^a\Z|^\Z"),
        (r"^a\$$", r"^a\$\Z"),
        (r"^[$]$", r"^[$]\Z"),
        (r"^[\]$]$", r"^[\]$]\Z"),
        (r"^\\$", r"^\\\Z"),
        ("a", "a"),
    ])
    def test_end_anchors_become_absolute(self, pattern: str, translated: str) -> None:
        assert ecmascript_pattern(pattern) == translated

    def test_the_keyword_ignores_non_strings_and_reports_the_original_pattern(self) -> None:
        from anvil_schema._validator import _Validator

        checker = _Validator({"pattern": "^a$"})
        assert checker.is_valid(5) and checker.is_valid("a")
        assert [error.message for error in checker.iter_errors("a\n")] == ["'a\\n' does not match '^a$'"]


class TestDialect:
    def test_a_document_in_another_dialect_is_refused(self, tmp_path: Path, monkeypatch) -> None:
        from anvil_schema import _validator

        (tmp_path / "run.schema.json").write_text(json.dumps(
            {"$schema": "http://json-schema.org/draft-07/schema#", "type": "object"}))
        monkeypatch.setattr(_validator, "_SCHEMA_DIR", tmp_path)
        with pytest.raises(ValueError, match="run.schema.json declares 'http://json-schema.org/draft-07/schema#', "
                                             "not 'https://json-schema.org/draft/2020-12/schema'"):
            _validator._load_resource("run")

    def test_every_published_document_loads_without_its_declaration(self) -> None:
        from anvil_schema import _validator

        for name in (*_validator.SCHEMA_NAMES, "defs"):
            assert "$schema" not in _validator._load_resource(name).contents
