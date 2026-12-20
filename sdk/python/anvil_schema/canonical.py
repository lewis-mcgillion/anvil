"""RFC 8785 JSON Canonicalization Scheme (JCS), and the MCP tool schema digest.

The one implementation of Anvil's canonical JSON form. The server
(``anvil_server.canonical``) re-exports it for projection hashing, fixture
matching and divergence detection, and capture adapters use it for
``arguments_schema_digest``, so every side computes identical bytes for
logically identical values. It refuses any input whose canonical form would be
ambiguous instead of silently coercing it.

Rejected inputs raise :class:`CanonicalizationError`:

* non-finite floats (``NaN``, ``Infinity``) have no JSON representation;
* integers outside the IEEE-754 exact range, because JCS defines numbers as
  doubles and a lossy round-trip would let two different values share bytes;
* non-``str`` object keys, which would otherwise be coerced and could collide;
* unpaired UTF-16 surrogates, which cannot be encoded as UTF-8;
* cycles, which would otherwise recurse until the interpreter fails.

Pure and in-memory: there is nothing to cancel and no resource to clean up.
"""

from __future__ import annotations

import hashlib
import re
import sys
from decimal import Decimal
from typing import Any

__all__ = [
    "MAX_EXACT_INTEGER",
    "CanonicalizationError",
    "canonicalize",
    "canonical_bytes",
    "tool_schema_digest",
]

# Largest integer magnitude that survives a float round-trip exactly.
MAX_EXACT_INTEGER = 2**53 - 1

_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\f": "\\f",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}
# Strings with no character that is escaped or rejected below are emitted as is.
_VERBATIM = re.compile('[^\\x00-\\x1f"\\\\\ud800-\udfff]*')


class CanonicalizationError(ValueError):
    """Raised when a value has no unambiguous canonical representation."""


def _format_number(value: int | float) -> str:
    if isinstance(value, bool):  # bool is an int subclass; handled by caller.
        raise CanonicalizationError("Booleans are not numbers")
    if isinstance(value, int):
        if abs(value) > MAX_EXACT_INTEGER:
            raise CanonicalizationError(
                f"Integer {value} exceeds the exact IEEE-754 range required by RFC 8785"
            )
        return str(value)
    if value != value or value in (float("inf"), float("-inf")):
        raise CanonicalizationError("Non-finite numbers have no JSON representation")
    if value == 0:
        return "0"  # Collapses -0.0, matching ECMAScript Number::toString.
    sign = "-" if value < 0 else ""
    return sign + _ecmascript_double(abs(value))


def _ecmascript_double(value: float) -> str:
    """Render a positive finite double exactly as ECMAScript ``Number::toString``."""
    if value.is_integer() and abs(value) <= MAX_EXACT_INTEGER:
        digits, exponent = str(int(value)), None
        stripped = digits.rstrip("0") or "0"
        k, n = len(stripped), len(digits)
        digits = stripped
    else:
        parts = Decimal(repr(value)).as_tuple()
        digits = "".join(str(digit) for digit in parts.digits)
        trimmed = digits.rstrip("0") or "0"
        n = int(parts.exponent) + len(digits)
        digits, k = trimmed, len(trimmed)
    exponent = n

    if k <= exponent <= 21:
        return digits + "0" * (exponent - k)
    if 0 < exponent <= 21:
        return digits[:exponent] + "." + digits[exponent:]
    if -6 < exponent <= 0:
        return "0." + "0" * (-exponent) + digits
    mantissa = digits if k == 1 else digits[0] + "." + digits[1:]
    power = exponent - 1
    return f"{mantissa}e{'+' if power >= 0 else '-'}{abs(power)}"


def _format_string(value: str) -> str:
    if _VERBATIM.fullmatch(value):
        return '"' + value + '"'
    out = ['"']
    for character in value:
        escape = _ESCAPES.get(character)
        if escape is not None:
            out.append(escape)
        elif character < "\u0020":
            out.append(f"\\u{ord(character):04x}")
        elif "\ud800" <= character <= "\udfff":
            raise CanonicalizationError("Unpaired UTF-16 surrogate cannot be encoded")
        else:
            out.append(character)
    out.append('"')
    return "".join(out)


def _sort_key(key: str) -> bytes:
    # RFC 8785 orders members by UTF-16 code unit; big-endian UTF-16 bytes
    # compare in exactly that order.
    try:
        return key.encode("utf-16-be")
    except UnicodeEncodeError as error:
        raise CanonicalizationError("Object key contains an unpaired surrogate") from error


#: Member order of each object shape seen, as ``(key, '"key":')`` pairs. A
#: projection holds thousands of objects with the same members, and sorting and
#: escaping their keys again for each one was most of the cost of hashing it
#: (#477). Bounded so recorded keys cannot pin memory: a shape is cached only
#: when everything its entry holds, measured with ``sys.getsizeof``, fits in
#: ``_MAX_CACHED_ENTRY_BYTES`` (#489). That counts the rendered keys as well as
#: the raw ones, since a control character renders as six characters and one
#: non-ASCII character makes CPython store a whole string at up to 4 bytes per
#: character. A shape over the bound is sorted each time instead, and a full
#: cache is emptied so a long-running process keeps caching new shapes.
#:
#: Worst case: 4096 entries of at most 8000 bytes each is 31.25 MiB, plus about
#: 0.3 MiB for the dict's own table, so a full cache stays under 32 MiB.
#: Before #489, keys bounded only by raw length let it reach about 126 MiB.
#: The byte bound also limits the members: even one-character keys take over
#: 150 bytes each, so no shape of more than about 50 members fits.
_MEMBER_ORDERS: dict[tuple[str, ...], tuple[tuple[str, str], ...]] = {}
_MAX_MEMBER_ORDERS = 4096
_MAX_CACHED_ENTRY_BYTES = 8000


def _entry_fits(keys: tuple[str, ...], order: tuple[tuple[str, str], ...]) -> bool:
    """Whether a cache entry fits in ``_MAX_CACHED_ENTRY_BYTES``: both tuples,
    each pair, each key and each ``"key":``. Stops counting once it is over,
    since a shape that never fits is measured again on every object."""
    size = sys.getsizeof(keys) + sys.getsizeof(order)
    for pair in order:
        size += sys.getsizeof(pair) + sys.getsizeof(pair[0]) + sys.getsizeof(pair[1])
        if size > _MAX_CACHED_ENTRY_BYTES:
            return False
    return True


def _members(value: dict) -> tuple[tuple[str, str], ...]:
    """``value``'s keys in canonical order, each with its rendered ``"key":``."""
    keys = tuple(value)
    for key in keys:
        if not isinstance(key, str):
            raise CanonicalizationError(
                f"Object keys must be strings, found {type(key).__name__}"
            )
    order = _MEMBER_ORDERS.get(keys)
    if order is None:
        order = tuple((key, _format_string(key) + ":") for key in sorted(keys, key=_sort_key))
        if _entry_fits(keys, order):
            if len(_MEMBER_ORDERS) >= _MAX_MEMBER_ORDERS:
                _MEMBER_ORDERS.clear()
            _MEMBER_ORDERS[keys] = order
    return order


def _write(value: Any, out: list[str], seen: set[int]) -> None:
    # Plain str, dict, list and int, nearly every value, are dispatched on
    # their exact type; anything else, subclasses included, takes the general path.
    kind = type(value)
    if kind is str:
        out.append('"' + value + '"' if _VERBATIM.fullmatch(value) else _format_string(value))
        return
    if kind is dict:
        if id(value) in seen:
            raise CanonicalizationError("Cycle detected while canonicalizing")
        seen.add(id(value))
        out.append("{")
        first = True
        for key, rendered in _members(value):
            if first:
                first = False
            else:
                out.append(",")
            out.append(rendered)
            _write(value[key], out, seen)
        out.append("}")
        seen.discard(id(value))
        return
    if kind is list:
        if id(value) in seen:
            raise CanonicalizationError("Cycle detected while canonicalizing")
        seen.add(id(value))
        out.append("[")
        first = True
        for item in value:
            if first:
                first = False
            else:
                out.append(",")
            _write(item, out, seen)
        out.append("]")
        seen.discard(id(value))
        return
    if kind is int:
        out.append(_format_number(value))
        return
    _write_any(value, out, seen)


def _write_any(value: Any, out: list[str], seen: set[int]) -> None:
    if value is None:
        out.append("null")
        return
    if value is True:
        out.append("true")
        return
    if value is False:
        out.append("false")
        return
    if isinstance(value, str):
        out.append(_format_string(value))
        return
    if isinstance(value, (int, float)):
        out.append(_format_number(value))
        return
    if isinstance(value, (list, tuple)):
        if id(value) in seen:
            raise CanonicalizationError("Cycle detected while canonicalizing")
        seen.add(id(value))
        out.append("[")
        for index, item in enumerate(value):
            if index:
                out.append(",")
            _write(item, out, seen)
        out.append("]")
        seen.discard(id(value))
        return
    if isinstance(value, dict):
        if id(value) in seen:
            raise CanonicalizationError("Cycle detected while canonicalizing")
        seen.add(id(value))
        for key in value:
            if not isinstance(key, str):
                raise CanonicalizationError(
                    f"Object keys must be strings, found {type(key).__name__}"
                )
        out.append("{")
        for index, key in enumerate(sorted(value, key=_sort_key)):
            if index:
                out.append(",")
            out.append(_format_string(key))
            out.append(":")
            _write(value[key], out, seen)
        out.append("}")
        seen.discard(id(value))
        return
    raise CanonicalizationError(f"Unsupported type {type(value).__name__}")


def canonicalize(value: Any) -> str:
    """Return the RFC 8785 canonical JSON text for ``value``."""
    out: list[str] = []
    _write(value, out, set())
    return "".join(out)


def canonical_bytes(value: Any) -> bytes:
    """Return the UTF-8 encoded canonical JSON for ``value``."""
    return canonicalize(value).encode("utf-8")


def tool_schema_digest(input_schema: dict[str, Any]) -> str:
    """The ``arguments_schema_digest`` of an MCP tool: lowercase hex SHA-256 of
    the RFC 8785 form of its ``inputSchema`` object.

    Capture adapters record it on ``tool.requested``; the MCP fixture server
    (``anvil_server.replay.mcp``) computes it, prefixed ``sha256:``, from the
    schema it serves, and a replayed call matches its recording only when the
    two agree. Raises :class:`TypeError` for anything but a JSON object and
    :class:`CanonicalizationError` for a schema with no canonical form.
    """
    if not isinstance(input_schema, dict):
        raise TypeError("An MCP tool inputSchema is a JSON object")
    return hashlib.sha256(canonical_bytes(input_schema)).hexdigest()
