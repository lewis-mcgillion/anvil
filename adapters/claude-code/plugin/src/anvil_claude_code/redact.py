"""Named credentials in text, redacted in the uploader before anything is sent.

The Anvil SDK's built-in patterns catch ``password=...`` only where the name
starts a word, so ``DB_PASSWORD=...``, ``AWS_SECRET_ACCESS_KEY=...``,
``client_secret: ...`` and a JSON ``"password": "..."`` inside a tool's
output or a file snapshot would leave the process in cleartext. This module
redacts the value of every assignment whose name holds a credential word:

- the name is split on ``_``, ``-``, ``.`` and case changes, and a part
  that is or ends with a credential word counts, so ``DB_PASSWORD``,
  ``PGPASSWORD`` and ``csrftoken`` do, and ``tokenizer`` or ``sort_key`` do not;
- ``name=value`` and ``name: value``, with the name bare or quoted;
- a quoted value (``"..."`` or ``'...'``) goes whole, spaces included, and
  keeps its quotes;
- a bare value runs to the next space, comma, semicolon or quote, and is
  redacted from 6 characters on, so ``token: true`` stays readable;
- an HTTP auth scheme (``Basic``, ``Bearer``, ``Digest`` ...) before a bare
  value is kept and the credential after it redacted;
- a YAML block scalar (``password: |`` or ``>``) loses every indented line
  that follows, replaced by one ``[REDACTED]`` line;
- only a credential name's value is consumed. After any other name
  (``https:``, ``env:``, ``redirect_uri=``) the scan goes on right after its
  separator, so ``https://h/?access_token=...`` and ``env:DB_PASSWORD=...``
  are still found.

The name stays, so a reader can see which credential was there. Every
repetition is bounded, each match must start where a name can start, and
each search starts where the last one ended, so a scan stays linear on
adversarial input. Standard library only.
"""

from __future__ import annotations

import re
from functools import lru_cache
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
#: A name part that ends with one of these is a credential: ``PGPASSWORD``, ``AWSSECRETKEY``.
_GLUED = tuple(sorted(CREDENTIAL_WORDS | {pair.replace(" ", "") for pair in CREDENTIAL_PAIRS}))
_WORD_BREAK = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_WORDS = re.compile(r"[A-Za-z0-9]+")
_NAME = r"[A-Za-z0-9_.-]{1,128}"
_NAME_START = r"(?<![A-Za-z0-9_.-])"
_SEP = r"\s{0,16}[:=]\s{0,16}"
_SCHEME = r"(?i:basic|bearer|digest|token|negotiate|ntlm|apikey|key|hoba|mutual)[ \t]{1,16}"
#: A name and its separator. Only a credential name's value is consumed, so a
#: name that is not one (``https:``, ``env:``, ``redirect_uri=``) never hides a
#: credential inside what follows it: the scan resumes right after its separator.
_ASSIGNMENT = re.compile(
    rf"(?:(?P<quote>[\"'])(?P<quoted_name>{_NAME})(?P=quote)|{_NAME_START}(?P<name>{_NAME})){_SEP}")
_QUOTED_VALUE = re.compile(
    r"(?P<open>[\"'])(?P<value>(?:(?!(?P=open))[^\\]|\\[\s\S]){1,4096})(?P=open)")
_BARE_VALUE = re.compile(rf"(?:{_SCHEME})?(?P<value>[^\s,;\"']{{6,4096}})")
_BLOCK_HEADER = re.compile(
    rf"(?P<indent>[ \t]{{0,128}})(?:-[ \t]{{1,16}})?(?P<quote>[\"']?)(?P<name>{_NAME})(?P=quote)"
    r"[ \t]{0,16}:[ \t]{1,16}[|>][-+0-9]{0,3}[ \t]{0,16}(?:#.{0,4096})?")


@lru_cache(maxsize=4096)
def is_credential_name(name: str) -> bool:
    words = [word.lower() for word in _WORDS.findall(_WORD_BREAK.sub(" ", name))]
    if any(word.endswith(_GLUED) for word in words):
        return True
    return any(f"{left} {right}" in CREDENTIAL_PAIRS for left, right in zip(words, words[1:]))


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _redact_blocks(text: str) -> str:
    """YAML block scalars under a credential name lose their indented lines."""
    if "|" not in text and ">" not in text:
        return text
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        out.append(line)
        index += 1
        header = _BLOCK_HEADER.fullmatch(line.rstrip("\r\n"))
        if header is None or not is_credential_name(header["name"]):
            continue
        base, last = len(header["indent"]), None
        for ahead in range(index, len(lines)):
            body = lines[ahead].rstrip("\r\n")
            if not body.strip():
                continue
            if _indent(body) <= base:
                break
            last = ahead
        if last is None:
            continue
        first = lines[index]
        ending = lines[last][len(lines[last].rstrip("\r\n")):]
        out.append(first[:_indent(first)] + MARKER + ending)
        index = last + 1
    return "".join(out)


def _redact_assignments(text: str) -> str:
    """Every credential name's quoted or bare value replaced, scanning left to right.

    Each search starts where the last match ended, and a value is read only
    after a credential name, so every character is scanned a bounded number
    of times.
    """
    out: list[str] = []
    done = position = 0
    while (match := _ASSIGNMENT.search(text, position)) is not None:
        position = match.end()
        if not is_credential_name(match["quoted_name"] or match["name"]):
            continue
        value = _QUOTED_VALUE.match(text, position) or _BARE_VALUE.match(text, position)
        if value is None:
            continue
        out += (text[done:value.start("value")], MARKER)
        done = position = value.end("value")
    return "".join(out) + text[done:] if out else text


def redact_named(text: str) -> str:
    """``text`` with the value of every named credential replaced."""
    return _redact_assignments(_redact_blocks(text))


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
