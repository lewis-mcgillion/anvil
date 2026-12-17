"""Core schema validation for Anvil's frozen v1 contract."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Literal, Union
from urllib.parse import urldefrag, urljoin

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


@lru_cache(maxsize=None)
def _compiled_pattern(pattern: str) -> re.Pattern[str]:
    """A schema ``pattern``, translated and compiled once rather than per check."""
    return re.compile(ecmascript_pattern(pattern))


def _pattern(validator, pattern, instance, schema):  # noqa: ANN001 (jsonschema keyword signature)
    if validator.is_type(instance, "string") and not _compiled_pattern(pattern).search(instance):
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


_ANNOTATIONS = frozenset({"$id", "$defs", "title", "description"})


def _inline(node: object, base: str, depth: int = 0) -> object:
    """``node`` with every ``$ref`` replaced by the schema it names.

    The frozen v1 documents are acyclic and use ``$ref`` alone in its object
    (beside at most a description), so the inlined schema applies exactly the
    same keywords without resolving a reference at validation time. Anything
    else is refused rather than approximated. Every other key is kept as is,
    so a property that happens to be named like a keyword is never dropped.
    """
    if depth > 32:
        raise ValueError("event schema is too deep, or recursive, to inline")
    if isinstance(node, list):
        return [_inline(item, base, depth + 1) for item in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        if set(node) - {"$ref", "description"}:
            raise ValueError("event schema has keywords beside a $ref")
        uri = urljoin(base, node["$ref"])
        resolved = _registry().resolver().lookup(uri)
        return _inline(resolved.contents, urldefrag(uri).url, depth + 1)
    return {key: _inline(value, base, depth + 1) for key, value in node.items()}


@lru_cache(maxsize=None)
def _event_validators() -> dict[str, jsonschema.Draft202012Validator]:
    """One prepared validator per event type, built once per process.

    The event schema is a ``oneOf`` whose branches each require ``type`` and
    fix it with a distinct ``const``. An event whose ``type`` names a branch
    therefore fails every other branch, and the ``oneOf`` holds exactly when
    that one branch does: checking the branch alone gives the same verdict
    for a fourteenth of the work, and inlining its references removes the
    per-check reference resolution.
    """
    base = f"{_BASE_URI}event.json"
    root = _registry().contents(base)
    if set(root) - _ANNOTATIONS - {"oneOf"}:
        raise ValueError("event schema has keywords beside its oneOf")
    validators: dict[str, jsonschema.Draft202012Validator] = {}
    for branch in root["oneOf"]:
        schema = _inline(branch, base)
        if not isinstance(schema, dict) or "type" not in schema.get("required", ()):
            raise ValueError("event schema branch does not require a type")
        event_type = schema["properties"]["type"]["const"]
        if not isinstance(event_type, str) or event_type in validators:
            raise ValueError("event schema branches are not discriminated by type")
        validators[event_type] = _Validator(
            schema, format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER)
    return validators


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


def validate_event(event: object) -> None:
    """Validate a decoded event against the v1 event schema.

    ``event`` is JSON data as :func:`json.loads` returns it. The verdict is
    that of ``validate("event", ...)`` on its JSON text; an event of a known
    type is checked against its own branch of the schema only, and anything
    else against the whole schema. Raises :class:`ValidationError`.
    """
    validator = None
    if isinstance(event, dict):
        event_type = event.get("type")
        if isinstance(event_type, str):
            validator = _event_validators().get(event_type)
    if validator is None:
        validator = _validator("event")
    try:
        validator.validate(event)
    except jsonschema.ValidationError as exc:
        raise ValidationError("event", _summarize(exc)) from exc
