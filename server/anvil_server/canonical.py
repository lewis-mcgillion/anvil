"""RFC 8785 JSON Canonicalization Scheme (JCS) with fail-closed value handling.

Canonical bytes are the single normalization primitive shared by projection
hashing, fixture matching and divergence detection. Every consumer must obtain
identical bytes for logically identical values, so the form itself lives in one
place, ``anvil_schema.canonical``, which capture adapters also use for MCP tool
schema digests. This module re-exports it and adds hashing and normalization
policies. Inputs with no unambiguous canonical form raise
:class:`CanonicalizationError` (see ``anvil_schema.canonical``).

The module performs no I/O and holds no resources, so there is nothing to clean
up and no cancellation semantics; callers own any surrounding timeouts.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from anvil_schema.canonical import (
    CanonicalizationError,
    canonical_bytes,
    canonicalize,
    tool_schema_digest,
)

__all__ = [
    "CanonicalizationError",
    "canonicalize",
    "canonical_bytes",
    "canonical_hash",
    "NormalizationEvidence",
    "NormalizationPolicy",
    "tool_schema_digest",
]

#: Why a recording that holds such a value cannot be hashed. Deliberately
#: generic: the offending value is recorded data and is not repeated.
NO_CANONICAL_FORM = ("recording holds a value with no canonical JSON form, such as an "
                     "integer outside \u00b1(2^53 - 1)")


def canonical_hash(value: Any) -> str:
    """Return the lowercase hex SHA-256 of ``value``'s canonical JSON."""
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


@dataclass(frozen=True)
class NormalizationEvidence:
    """What a policy actually did to a document.

    A comparison must be able to state which evidence was dropped before the
    values were hashed, and which configured ignores had no effect. An ignore
    that silently matches nothing is how a policy drifts away from the data it
    was written for, so it is reported rather than discarded.
    """

    removed: tuple[str, ...] = ()
    unmatched: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, list[str]]:
        """Return the serializable form recorded in comparison reports."""
        return {"removed": list(self.removed), "unmatched": list(self.unmatched)}


class NormalizationPolicy:
    """Explicitly configured, versioned comparison normalization.

    Only the JSON pointers listed in ``ignore_pointers`` are removed, and every
    removal is recorded so a comparison can report that evidence was dropped.
    Policies cannot hide fields implicitly: a pointer that matches nothing is
    reported as unmatched rather than passing silently, and a pointer may not be
    the document root.
    """

    VERSION = "1"

    def __init__(
        self,
        ignore_pointers: tuple[str, ...] = (),
        *,
        normalize_whitespace: bool = False,
        casefold_strings: bool = False,
    ) -> None:
        for pointer in ignore_pointers:
            if not pointer.startswith("/"):
                raise ValueError(f"JSON pointer {pointer!r} must start with '/'")
        self.ignore_pointers = tuple(sorted(set(ignore_pointers)))
        self.normalize_whitespace = normalize_whitespace
        self.casefold_strings = casefold_strings

    def descriptor(self) -> dict[str, Any]:
        """Return the serializable policy identity recorded in reports."""
        return {
            "version": self.VERSION,
            "ignore_pointers": list(self.ignore_pointers),
            "normalize_whitespace": self.normalize_whitespace,
            "casefold_strings": self.casefold_strings,
        }

    def apply(self, value: Any) -> tuple[Any, NormalizationEvidence]:
        """Return the normalized copy of ``value`` and what the policy did.

        The second element reports both the pointers that were removed and the
        configured pointers that matched nothing, so a report can never imply
        that a field was absent when the ignore was simply misdirected.
        """
        removed: list[str] = []
        unmatched: list[str] = []
        result = _deep_copy(value)
        for pointer in self.ignore_pointers:
            if _remove_pointer(result, pointer):
                removed.append(pointer)
            else:
                unmatched.append(pointer)
        if self.normalize_whitespace or self.casefold_strings:
            result = self._map_strings(result)
        return result, NormalizationEvidence(tuple(removed), tuple(unmatched))

    def _map_strings(self, value: Any) -> Any:
        if isinstance(value, str):
            text = " ".join(value.split()) if self.normalize_whitespace else value
            return text.casefold() if self.casefold_strings else text
        if isinstance(value, list):
            return [self._map_strings(item) for item in value]
        if isinstance(value, dict):
            return {key: self._map_strings(item) for key, item in value.items()}
        return value

    def canonical_hash(self, value: Any) -> str:
        normalized, _ = self.apply(value)
        return canonical_hash({"policy": self.descriptor(), "value": normalized})


def _deep_copy(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _deep_copy(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_deep_copy(item) for item in value]
    return value


def _unescape(token: str) -> str:
    return token.replace("~1", "/").replace("~0", "~")


def _remove_pointer(document: Any, pointer: str) -> bool:
    tokens = [_unescape(token) for token in pointer.split("/")[1:]]
    if not tokens:
        raise ValueError("Refusing to ignore the document root")
    cursor = document
    for token in tokens[:-1]:
        if isinstance(cursor, dict):
            if token not in cursor:
                return False
            cursor = cursor[token]
        elif isinstance(cursor, list):
            if not token.isdigit() or int(token) >= len(cursor):
                return False
            cursor = cursor[int(token)]
        else:
            return False
    last = tokens[-1]
    if isinstance(cursor, dict) and last in cursor:
        del cursor[last]
        return True
    if isinstance(cursor, list) and last.isdigit() and int(last) < len(cursor):
        del cursor[int(last)]
        return True
    return False
