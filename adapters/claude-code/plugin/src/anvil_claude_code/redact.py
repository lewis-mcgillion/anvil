"""Named credentials in text, redacted in the uploader before anything is sent.

The Anvil SDK's built-in patterns catch ``password=...`` only where the name
starts a word, so ``DB_PASSWORD=...``, ``AWS_SECRET_ACCESS_KEY=...``,
``client_secret: ...`` and a JSON ``"password": "..."`` inside a tool's
output or a file snapshot would leave the process in cleartext. This module
applies the same rule as the server's mandatory policy
(``anvil_server.policy``): a ``name=value``, ``name: value`` or
``"name": "value"`` whose name contains a credential word, split on ``_``,
``-``, ``.`` and case changes, has its value replaced. The name stays, so a
reader can see which credential was there, and ``tokenizer=...`` or
``sort_key=...`` are kept.

Every repetition is bounded and each match must start where a name can
start, so a scan stays linear on adversarial input. Standard library only.
"""

from __future__ import annotations

import re
from typing import Any

MARKER = "[REDACTED]"
MAX_DEPTH = 64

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
_NAME = r"[A-Za-z0-9_.-]{1,128}"
_QUOTED_ASSIGNMENT = re.compile(
    rf'"(?P<name>{_NAME})"(?P<sep>\s{{0,16}}:\s{{0,16}})"(?P<value>(?:[^"\\]|\\.){{1,4096}})"')
_BARE_ASSIGNMENT = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?P<name>{_NAME})(?P<sep>\s{{0,16}}[:=]\s{{0,16}})"
    r"(?P<value>[^\s,;\"']{6,4096})")


def is_credential_name(name: str) -> bool:
    words = [word.lower() for word in _WORDS.findall(_WORD_BREAK.sub(" ", name))]
    if any(word in CREDENTIAL_WORDS for word in words):
        return True
    return any(f"{left} {right}" in CREDENTIAL_PAIRS for left, right in zip(words, words[1:]))


def _named(match: re.Match[str]) -> str:
    if not is_credential_name(match["name"]):
        return match[0]
    if match[0].startswith('"'):
        return f'"{match["name"]}"{match["sep"]}"{MARKER}"'
    return f'{match["name"]}{match["sep"]}{MARKER}'


def redact_named(text: str) -> str:
    """``text`` with the value of every named credential replaced."""
    text = _QUOTED_ASSIGNMENT.sub(_named, text)
    return _BARE_ASSIGNMENT.sub(_named, text)


def _pointer(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


def scrub(value: Any, path: str, redactions: set[str], depth: int = 0) -> Any:
    """A copy of JSON ``value`` with named credentials redacted in every string.

    Each changed string's JSON pointer is added to ``redactions``.
    """
    if depth > MAX_DEPTH:
        raise ValueError("capture payload exceeds maximum nesting")
    if isinstance(value, str):
        result = redact_named(value)
        if result != value:
            redactions.add(path)
        return result
    if isinstance(value, list):
        return [scrub(item, f"{path}/{index}", redactions, depth + 1)
                for index, item in enumerate(value)]
    if isinstance(value, dict):
        return {key: scrub(item, f"{path}/{_pointer(str(key))}", redactions, depth + 1)
                for key, item in value.items()}
    return value
