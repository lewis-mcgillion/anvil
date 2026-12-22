"""Fail-closed, copy-on-capture payload policy. Never stores original payloads."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Mapping

from anvil_schema.capture_policy import _ASSIGNMENT_HEAD, CREDENTIAL_SUFFIXES, _redacted_spans

from ._types import EventType, JSON

_FIELDS = {
    "run.started": {"agent_name", "adapter", "adapter_version", "input"},
    "run.completed": {"outcome", "output", "usage"},
    "run.failed": {"error"},
    "message.created": {"role", "content"},
    "model.requested": {"model", "provider", "request"},
    "model.chunk": {"chunk_index", "chunk"},
    "model.completed": {"model", "response", "usage"},
    "model.failed": {"model", "error"},
    "tool.requested": {"tool_name", "arguments", "arguments_schema_digest"},
    "tool.completed": {"tool_name", "arguments", "result", "duration_ms"},
    "tool.failed": {"tool_name", "arguments", "error"},
    "state.checkpoint": {"state", "label"},
    "capture.gap": {"after_sequence", "expected_count", "reason", "detail"},
    "fault.applied": {"fault_id", "fault_type", "target_invocation_id", "parameters", "simulated_latency_ms"},
}
_SENSITIVE = {
    "input", "output", "content", "request", "response", "arguments", "result",
    "state", "parameters", "detail", "label",
}
# A key names a credential when any of its words (or adjacent word pairs) is a
# credential word, or any word ends in one of the server's CREDENTIAL_SUFFIXES
# (`PGPASSWORD`, `accesstoken`): the same rule the server applies, so the SDK
# never exports a value the server would have to scrub. Words split on case
# changes and on letter/digit boundaries, so `apiKey2`, `new_password1` and
# `token1` count.
# Matching is word-aware rather than substring-based, so `tokenizer`,
# `secretary` and `passwordless` are kept.
#
# One narrowing, which the server does not need because it only removes and
# never fails a schema: a key whose last word says it describes a credential
# rather than holds one (`prompt_token_count`, `token_limit`, `auth_enabled`,
# `cookie_banner_shown`) is kept. Its value is a count, flag or label, and
# redacting it destroyed usage evidence and broke integer usage fields.
#
# Plurals name credentials too (`api_keys`, `refresh_tokens`, `secrets`). The
# one plural that usually does not is `tokens` in a usage count (`max_tokens`,
# `input_tokens`, `cache_read_input_tokens`): `tokens` is kept only when it is
# the first word or every word before it is a usage word, so `access_tokens`
# and `github_tokens` are still scrubbed. Numbers before it are skipped.
#
# Three Anthropic usage shapes are kept as well, each with exactly these words
# before `tokens` (later words that name no credential are kept): a Messages
# request's `budget_tokens`, `thinking_tokens`, and cache usage by lifetime
# `ephemeral_<digits><s|m|h|d>_input_tokens` (`ephemeral_5m_input_tokens`,
# `ephemeral_1h_input_tokens`). None of these words is a usage word anywhere
# else: ephemeral tokens are a credential (`ephemeral_tokens` and
# `cached_ephemeral_tokens` are scrubbed), and a unit after a number is not
# skipped anywhere else (`1p_tokens`, `max_5m_tokens` are scrubbed).
_CREDENTIAL_WORDS = frozenset({
    "authorization", "auth", "token", "secret", "password", "passwd",
    "passphrase", "credential", "credentials", "cookie", "apikey", "bearer",
})
# Plural spellings, mapped to the singular so pairs such as `api keys` match.
_SINGULAR = {
    "authorizations": "authorization", "auths": "auth", "secrets": "secret",
    "passwords": "password", "passwds": "passwd", "passphrases": "passphrase",
    "cookies": "cookie", "apikeys": "apikey", "bearers": "bearer", "keys": "key",
}
_USAGE_WORDS = frozenset({
    "max", "min", "maximum", "minimum", "input", "output", "total", "cached", "cache",
    "read", "creation", "prompt", "completion", "reasoning", "candidates", "audio",
    "text", "image", "num", "n", "used", "remaining", "thoughts", "tool", "use",
    "context", "response", "request", "generated", "accepted", "rejected",
    "prediction", "billed",
})
_UNITS = frozenset({"s", "m", "h", "d"})
_CREDENTIAL_PAIRS = frozenset({
    ("api", "key"), ("private", "key"), ("secret", "key"), ("session", "key"),
    ("access", "key"), ("signing", "key"), ("encryption", "key"), ("set", "cookie"),
    ("mysql", "pwd"),
})
_METADATA = frozenset({
    "count", "counts", "limit", "limits", "budget", "usage", "length", "size", "total",
    "enabled", "disabled", "required", "shown", "banner", "policy", "type",
})
_WORD_BREAK = re.compile(
    r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|(?<=[A-Za-z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])"
)
_WORDS = re.compile(r"[A-Za-z0-9]+")


def _is_anthropic_usage(words: list[str]) -> bool:
    """The words before `tokens` in `budget_tokens`, `thinking_tokens` or `ephemeral_5m_input_tokens`."""
    if words in (["budget"], ["thinking"]):
        return True
    return (len(words) == 4 and words[0] == "ephemeral" and words[1].isdigit()
            and words[2] in _UNITS and words[3] == "input")


def _singular(words: list[str], index: int) -> str:
    word = words[index]
    if word == "tokens":
        earlier = words[:index]
        if (all(other in _USAGE_WORDS for other in earlier if not other.isdigit())
                or _is_anthropic_usage(earlier)):
            return "tokens"
        return "token"
    return _SINGULAR.get(word, word)


def _is_credential_key(key: str) -> bool:
    words = [word.lower() for word in _WORDS.findall(_WORD_BREAK.sub(" ", key))]
    words = [_singular(words, index) for index in range(len(words))]
    named = any(word in _CREDENTIAL_WORDS or word.endswith(CREDENTIAL_SUFFIXES) for word in words) or any(
        pair in _CREDENTIAL_PAIRS for pair in zip(words, words[1:])
    )
    if not named:
        return False
    described = [word for word in words if not word.isdigit()]
    return described[-1] not in _METADATA


_PATTERNS = (
    r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*",
    # A name ending in a credential word, so `DB_PASSWORD=` and `client_secret:`
    # count while `tokenizer=` and `max_tokens=` do not. The lookbehind starts a
    # match only where a name starts, which keeps the scan linear.
    r"(?i)(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]*(?:api[_-]?key|password|passwd|secret|token)\s*[:=]\s*[^\s,;]+",
    r"\bsk-[A-Za-z0-9_-]+",
)
_MARKER = "[REDACTED]"
# Inline assignments to any other name the key rule calls a credential
# (`AWS_SECRET_ACCESS_KEY=`, `password_hash:`, `auth=`), so the SDK scrubs every
# assignment the server would, except to metadata names such as `token_count=`.
# Names are read with the server's assignment head, and a head inside a value
# already read is skipped, so an innocent name (`env: auth=...`) never hides the
# credential after it.
_ASSIGNMENT_VALUE = re.compile(r"[^\s,;]+")


def _named_assignment_spans(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    end = 0
    for head in _ASSIGNMENT_HEAD.finditer(text):
        if head.start() < end or not _is_credential_key(head["name"]):
            continue
        value = _ASSIGNMENT_VALUE.match(text, head.end())
        if value is None:
            continue
        spans.append((head.start(), value.end()))
        end = value.end()
    return spans


def _scrub_text(text: str, patterns: tuple[re.Pattern[str], ...]) -> str:
    """`text` with every slice a rule matches replaced by the marker.

    Every rule reads `text` as it is: the built-in and custom patterns, the
    named assignments and, once any of those matches, the server's own value
    scrub (`_redacted_spans`). The union of their slices is replaced once, so a
    custom pattern removes all it matches, and no rule can cut a credential's
    name from its value (`Authorization: Basic <b64>`) and leave the server
    unable to find it. A string no SDK rule matches is sent as it is, so
    `token_count=123456` stays.
    """
    spans = [match.span() for pattern in patterns for match in pattern.finditer(text)
             if match.end() > match.start()]
    spans += _named_assignment_spans(text)
    if not spans:
        return text
    parts: list[str] = []
    position = 0
    for start, end in sorted(spans + _redacted_spans(text)):
        if start > position:
            parts += (text[position:start], _MARKER)
        elif not parts:
            parts.append(_MARKER)
        position = max(position, end)
    return "".join(parts) + text[position:]


def _pointer(value: str) -> str:
    return value.replace("~", "~0").replace("/", "~1")


@dataclass(frozen=True)
class RedactionPolicy:
    """Only listed payload JSON pointers opt arbitrary data into capture.

    An allowed pointer includes its descendants. Deny pointers take precedence.
    Stream chunks and exception messages are always omitted: secrets can straddle
    chunk boundaries or be embedded in arbitrary exception text.
    """

    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    patterns: tuple[str, ...] = ()
    # The built-in and policy patterns, compiled once with the policy rather
    # than on every capture call. Not part of the policy's value.
    _compiled: tuple[re.Pattern[str], ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        for path in (*self.allow, *self.deny):
            if not isinstance(path, str) or not path.startswith("/") or re.search(r"~(?![01])", path):
                raise ValueError("redaction paths must be non-root RFC 6901 pointers")
        object.__setattr__(self, "_compiled", tuple(re.compile(p) for p in (*_PATTERNS, *self.patterns)))

    def apply(self, event_type: EventType, payload: Mapping[str, JSON]) -> dict[str, JSON]:
        if event_type not in _FIELDS:
            raise ValueError("unsupported event type")
        redactions: set[str] = set()
        patterns = self._compiled

        def scrub(value: JSON, path: str, depth: int = 0) -> JSON:
            if depth > 64:
                raise ValueError("capture payload exceeds maximum nesting")
            if any(path == p or path.startswith(p + "/") for p in self.deny):
                redactions.add(path)
                return _MARKER
            if isinstance(value, str):
                result = _scrub_text(value, patterns)
                if result != value:
                    redactions.add(path)
                return result
            if value is None or type(value) in (bool, int):
                return value
            if isinstance(value, float) and math.isfinite(value):
                return value
            if isinstance(value, list):
                return [scrub(v, f"{path}/{i}", depth + 1) for i, v in enumerate(value)]
            if isinstance(value, dict):
                result_object: dict[str, JSON] = {}
                for key, child in value.items():
                    if not isinstance(key, str):
                        raise ValueError("capture JSON keys must be strings")
                    if any(p.search(key) for p in patterns) or _named_assignment_spans(key):
                        redactions.add(path)
                        continue
                    child_path = f"{path}/{_pointer(key)}"
                    if _is_credential_key(key):
                        result_object[key] = _MARKER
                        redactions.add(child_path)
                    else:
                        result_object[key] = scrub(child, child_path, depth + 1)
                return result_object
            raise ValueError("capture values must be finite JSON data")

        result: dict[str, JSON] = {}
        for field in _FIELDS[event_type]:
            if field not in payload:
                continue
            path = "/" + field
            value = payload[field]
            if field == "error":
                result[field] = {"type": "agent_error", "message": _MARKER}
                redactions.add(path)
            elif field == "chunk":
                result[field] = _MARKER
                redactions.add(path)
            elif field in _SENSITIVE:
                if any(path == p or path.startswith(p + "/") for p in self.allow):
                    result[field] = scrub(value, path)
                elif isinstance(value, dict) and any(p.startswith(path + "/") for p in self.allow):
                    # Preserve structural objects (e.g. request), but only copy opted-in children.
                    def select(obj: dict[str, JSON], parent: str) -> dict[str, JSON]:
                        selected: dict[str, JSON] = {}
                        for key, child in obj.items():
                            if not isinstance(key, str):
                                raise ValueError("capture JSON keys must be strings")
                            child_path = parent + "/" + _pointer(key)
                            if any(child_path == p or child_path.startswith(p + "/") for p in self.allow):
                                selected[key] = child
                            elif isinstance(child, dict) and any(p.startswith(child_path + "/") for p in self.allow):
                                selected[key] = select(child, child_path)
                            else:
                                redactions.add(parent)
                        return selected
                    result[field] = scrub(select(value, path), path)
                else:
                    result[field] = {} if field == "request" else _MARKER
                    redactions.add(path)
            else:
                result[field] = scrub(value, path)
        if set(payload) - (_FIELDS[event_type] | {"redactions", "replay_safe"}):
            redactions.add("")
        result["redactions"] = sorted(redactions)
        result["replay_safe"] = not redactions and payload.get("replay_safe", True) is True and event_type != "capture.gap"
        return result
