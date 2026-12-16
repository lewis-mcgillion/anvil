"""Mandatory server-side capture policy (ANVIL-067).

The SDK redacts before export, but the API is a public surface: anything that
can obtain a write-scoped key can POST events directly and bypass the SDK
entirely. A policy that only exists client-side is therefore not a policy, so
this module re-applies a *mandatory* subset on the server, on every path into
storage, with no way for the uploader to opt out.

Two deliberate properties:

* It is **not configurable per request**. A caller cannot disable it, because
  the only callers who would want to are exactly the ones it exists for.
* Redacting makes the payload **replay-ineligible**. The original value is
  gone, and supplying ``[REDACTED]`` to a tool or model during replay would be
  fabricating evidence rather than reproducing it. Marking the event unsafe is
  the honest outcome; silently replaying a placeholder is not.

This is narrower than the SDK policy on purpose. The SDK can afford to be
allowlist-based because the application author knows what their payloads mean.
The server cannot: it sees arbitrary projects' data and must not quietly
destroy legitimate evidence. So it removes only what is credential-shaped on
any reading, and leaves judgement calls to the SDK.
"""

from __future__ import annotations

import re
from typing import Any

MARKER = "[REDACTED]"
MAX_DEPTH = 64

# Keys whose *value* is a credential regardless of what the surrounding
# payload means. Matched on the key, so the value never has to be inspected,
# compared or logged in order to decide.
#
# Matching is word-aware rather than substring-based. `token` must not condemn
# `tokenizer`, and `key` must not condemn `sort_key`: a false positive silently
# destroys legitimate evidence, which is a worse failure here than a narrow
# rule, because nobody finds out until they need the data.
CREDENTIAL_WORDS = frozenset({
    "authorization", "auth", "token", "secret", "password", "passwd",
    "passphrase", "credential", "credentials", "cookie", "apikey", "bearer",
})
CREDENTIAL_PAIRS = frozenset({
    "api key", "private key", "secret key", "session key", "access key",
    "signing key", "encryption key", "set cookie",
})
_WORD_BREAK = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_WORDS = re.compile(r"[A-Za-z0-9]+")


def is_credential_key(key: str) -> bool:
    """Whether a payload key names a credential."""
    words = [word.lower() for word in _WORDS.findall(_WORD_BREAK.sub(" ", key))]
    if any(word in CREDENTIAL_WORDS for word in words):
        return True
    return any(f"{left} {right}" in CREDENTIAL_PAIRS
               for left, right in zip(words, words[1:]))


# Values that are credential-shaped on their own. These are deliberately
# high-confidence: a false positive destroys real evidence, so patterns that
# merely look suspicious are not included.
CREDENTIAL_VALUES = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{8,}=*"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
)

# Credentials written next to their name inside a string. The name decides,
# with the same word-aware rule as payload keys, so `client_secret=...` and
# `AWS_SECRET_ACCESS_KEY=...` are redacted while `tokenizer=...` and
# `sort_key=...` are kept. Only the value is replaced: the name stays, so a
# reader can see which credential was there.
#
# Every repetition is bounded and every match must start where a name can
# start, so each starting position costs a bounded number of steps and a
# scan stays linear on adversarial input.
_NAME = r"[A-Za-z0-9_.-]{1,128}"
# `"name": "value"`, as in a JSON document carried inside a string.
_QUOTED_ASSIGNMENT = re.compile(
    rf'"(?P<name>{_NAME})"(?P<sep>\s{{0,16}}:\s{{0,16}})"(?P<value>(?:[^"\\]|\\.){{1,4096}})"')
# `name=value` or `name: value`, as in environment dumps, logs and configs.
_BARE_ASSIGNMENT = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?P<name>{_NAME})(?P<sep>\s{{0,16}}[:=]\s{{0,16}})"
    r"(?P<value>[^\s,;\"']{6,4096})")
# The password in URL userinfo: `scheme://user:password@host`.
_URL_PASSWORD = re.compile(
    r"(?<![A-Za-z0-9+.-])(?P<prefix>[A-Za-z][A-Za-z0-9+.-]{0,31}://[^/\s:@]{0,256}:)"
    r"(?P<password>[^/\s@]{1,256})@")


def _redact_named(match: re.Match[str]) -> str:
    if not is_credential_key(match["name"]):
        return match[0]
    quote = '"' if match[0].startswith('"') else ""
    value = f'"{MARKER}"' if quote else MARKER
    return f'{quote}{match["name"]}{quote}{match["sep"]}{value}'

# PEM private-key blocks are matched in two steps rather than with one
# `BEGIN[\s\S]*?END` regex. That regex rescans to the end of the string for
# every unterminated header, so a payload of repeated headers costs quadratic
# time on the event loop. Here each header looks for its footer once, and if
# the first header has no footer then no later one can either, so the scan
# stops: the whole string is read a bounded number of times.
_PRIVATE_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_PRIVATE_KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")


def _redact_private_keys(value: str) -> str:
    parts: list[str] = []
    position = 0
    while (begin := _PRIVATE_KEY_BEGIN.search(value, position)) is not None:
        end = _PRIVATE_KEY_END.search(value, begin.end())
        if end is None:
            break
        parts.append(value[position:begin.start()])
        parts.append(MARKER)
        position = end.end()
    if not parts:
        return value
    parts.append(value[position:])
    return "".join(parts)


def _redact_values(value: str) -> str:
    # Private keys are removed after the token patterns and before the named
    # credentials, the order the single-regex version applied them in.
    for pattern in CREDENTIAL_VALUES:
        value = pattern.sub(MARKER, value)
    value = _redact_private_keys(value)
    value = _QUOTED_ASSIGNMENT.sub(_redact_named, value)
    value = _BARE_ASSIGNMENT.sub(_redact_named, value)
    return _URL_PASSWORD.sub(lambda match: f"{match['prefix']}{MARKER}@", value)


def _is_credential_header(value: dict) -> bool:
    """A `{name, value}` pair, as HTTP headers are often recorded, naming a credential."""
    name = value.get("name")
    return "value" in value and isinstance(name, str) and is_credential_key(name)


class PolicyError(ValueError):
    """A payload that cannot be made safe.

    The message never contains any part of the payload. An error that quotes
    the value it rejected would leak the exact secret the policy exists to
    remove, into logs and into the client's error response.
    """


def _pointer_token(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


# A JSON pointer (RFC 6901) to a field below the root: one or more `/token`
# segments, where `~` only appears as the escapes `~0` and `~1`.
_POINTER = re.compile(r"(?:/(?:[^~/]|~[01])*)+")


def _declared_pointers(declared: Any) -> list[str]:
    """Validate the client's declared `redactions` as JSON pointers.

    The list is stored and exported verbatim, so it must not be a side channel
    around the scrub: anything that is not a pointer, or a pointer that carries
    a credential-shaped value, is refused rather than stored.
    """
    if declared is None:
        return []
    if not isinstance(declared, list):
        raise PolicyError("redactions must be a list of JSON pointers")
    for pointer in declared:
        if not isinstance(pointer, str) or _POINTER.fullmatch(pointer) is None:
            raise PolicyError("redactions must be a list of JSON pointers")
        if _redact_values(pointer) != pointer:
            raise PolicyError("redactions must not contain credential-shaped values")
    return declared


def enforce(event_type: str, payload: dict) -> tuple[dict, list[str]]:
    """Return a scrubbed payload and the JSON pointers that were redacted.

    The returned payload is a new object; the caller's payload is never
    mutated, so a rejected batch cannot leave a half-scrubbed object behind.
    """
    redacted: set[str] = set()

    def scrub(value: Any, path: str, depth: int) -> Any:
        if depth > MAX_DEPTH:
            raise PolicyError("payload exceeds maximum nesting depth")
        if isinstance(value, str):
            result = _redact_values(value)
            if result != value:
                redacted.add(path)
            return result
        if isinstance(value, list):
            return [scrub(item, f"{path}/{index}", depth + 1)
                    for index, item in enumerate(value)]
        if isinstance(value, dict):
            scrubbed: dict[str, Any] = {}
            header = _is_credential_header(value)
            for key, child in value.items():
                if not isinstance(key, str):
                    raise PolicyError("payload object keys must be strings")
                child_path = f"{path}/{_pointer_token(key)}"
                if is_credential_key(key) or (header and key == "value"):
                    # Replaced rather than dropped: a reader needs to see that
                    # the field was present, otherwise a redacted credential is
                    # indistinguishable from one that was never sent.
                    scrubbed[key] = MARKER
                    redacted.add(child_path)
                else:
                    scrubbed[key] = scrub(child, child_path, depth + 1)
            return scrubbed
        return value

    result: dict[str, Any] = {}
    header = _is_credential_header(payload)
    for key, value in payload.items():
        if key in ("redactions", "replay_safe"):
            continue
        if not isinstance(key, str):
            raise PolicyError("payload object keys must be strings")
        child_path = f"/{_pointer_token(key)}"
        if is_credential_key(key) or (header and key == "value"):
            result[key] = MARKER
            redacted.add(child_path)
        else:
            result[key] = scrub(value, child_path, 0)

    declared = _declared_pointers(payload.get("redactions"))
    # The client's own declared redactions are preserved. They describe data
    # that was already removed before export, which the server cannot observe
    # and must not silently drop from the record.
    pointers = sorted({*declared, *redacted})
    if pointers:
        result["redactions"] = pointers

    declared_safe = payload.get("replay_safe")
    if declared_safe is not None:
        # Server-side redaction can only ever remove replay eligibility, never
        # grant it, so the two sources combine with `and`.
        result["replay_safe"] = bool(declared_safe) and not redacted
    elif redacted:
        result["replay_safe"] = False

    return result, sorted(redacted)
