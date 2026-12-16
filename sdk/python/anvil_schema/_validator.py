"""Core schema validation for Anvil's frozen v1 contract."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Literal, Union

import jsonschema
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

SchemaName = Literal[
    "event", "run", "stream", "artifact", "seal", "capture-gap", "manifest"
]

SCHEMA_NAMES: tuple[str, ...] = (
    "event",
    "run",
    "stream",
    "artifact",
    "seal",
    "capture-gap",
    "manifest",
)

_BASE_URI = "https://anvil.dev/schemas/v1/"
_SCHEMA_DIR = Path(__file__).resolve().parent / "schemas"
if not _SCHEMA_DIR.is_dir():
    _SCHEMA_DIR = Path(__file__).resolve().parents[3] / "schemas" / "v1"


class ValidationError(Exception):
    """A document failed schema validation.

    Raised explicitly; the validator never silently accepts or coerces
    input. Malformed JSON is reported as a ValidationError too.
    """

    def __init__(self, schema: str, details: str) -> None:
        self.schema = schema
        self.details = details
        super().__init__(f"anvil schema {schema} v1: validation failed: {details}")


_DIALECT = "https://json-schema.org/draft/2020-12/schema"


def _load_resource(name: str) -> Resource:
    path = _SCHEMA_DIR / f"{name}.schema.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    # Each frozen document declares "$schema": draft 2020-12. Following a
    # $ref into a document that names a dialect switches to that dialect's
    # stock validator, dropping the ECMAScript pattern keyword, so the
    # declaration is checked here and the dialect pinned instead.
    dialect = doc.pop("$schema", None)
    if dialect != _DIALECT:
        raise ValueError(f"{path.name} declares {dialect!r}, not {_DIALECT!r}")
    return DRAFT202012.create_resource(doc)


@lru_cache(maxsize=None)
def _registry() -> Registry:
    resources = [(f"{_BASE_URI}{name}.json", _load_resource(name)) for name in (*SCHEMA_NAMES, "defs")]
    return Registry().with_resources(resources)


def ecmascript_pattern(pattern: str) -> str:
    """Translate an ECMAScript ``pattern`` so Python matches what Ajv matches.

    Without the multiline flag, ECMAScript ``$`` matches only at the end of
    the string, while Python's also matches before a final newline. Every
    unescaped ``$`` outside a character class becomes ``\\Z``.
    """
    out: list[str] = []
    in_class = escaped = False
    for char in pattern:
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        elif char == "$" and not in_class:
            char = "\\Z"
        out.append(char)
    return "".join(out)


def _pattern(validator, pattern, instance, schema):  # noqa: ANN001 (jsonschema keyword signature)
    if validator.is_type(instance, "string") and not re.search(ecmascript_pattern(pattern), instance):
        yield jsonschema.ValidationError(f"{instance!r} does not match {pattern!r}")


_Validator = jsonschema.validators.extend(jsonschema.Draft202012Validator, {"pattern": _pattern})


def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not valid JSON")


@lru_cache(maxsize=None)
def _validator(schema: str) -> jsonschema.Draft202012Validator:
    return _Validator(
        {"$ref": f"{_BASE_URI}{schema}.json"},
        registry=_registry(),
        format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER,
    )


def _summarize(error: jsonschema.ValidationError) -> str:
    parts: list[str] = []
    stack = [error]
    while stack and len(parts) < 4:
        err = stack.pop(0)
        if err.context:
            stack.extend(err.context)
            continue
        loc = "/" + "/".join(str(p) for p in err.absolute_path)
        parts.append(f"{err.message} at {loc}")
    return "; ".join(parts) if parts else str(error.message)


def validate(schema: Union[SchemaName, str], data: Union[bytes, str]) -> None:
    """Validate ``data`` (JSON text) against the named v1 schema.

    Returns ``None`` for valid documents and raises :class:`ValidationError`
    otherwise, including for malformed JSON or an unknown schema name.
    """
    if schema not in SCHEMA_NAMES:
        raise ValidationError(str(schema), f"unknown schema {schema!r}")
    try:
        doc = json.loads(data, parse_constant=_reject_constant)
    except ValueError as exc:
        raise ValidationError(str(schema), f"invalid JSON: {exc}") from exc
    try:
        _validator(str(schema)).validate(doc)
    except jsonschema.ValidationError as exc:
        raise ValidationError(str(schema), _summarize(exc)) from exc
