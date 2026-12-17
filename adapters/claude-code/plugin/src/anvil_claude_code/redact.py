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
- three passes find values in the same text, and every value any of them
  finds is redacted, so no pass can undo another's: quoted assignments, bare
  assignments, then a scan for credentials inside other values. After a name
  that is not a credential (``https:``, ``env:``, ``redirect_uri=``) the scan
  goes on right after its separator, so ``https://h/?access_token=...`` and
  ``env:DB_PASSWORD=...`` are found. When a credential name's bare value
  stops inside another credential's name and separator
  (``credentials: DB_PASSWORD="..."``, ``auth:\\n  password: ...``) it goes
  on at that name, so the nested value is found too.

The name stays, so a reader can see which credential was there. Every
repetition is bounded, each match must start where a name can start, and
each search starts at or after where the last one ended, so a scan stays
linear on adversarial input. Standard library only.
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
_QUOTED_ASSIGNMENT = re.compile(
    rf"(?:(?P<quote>[\"'])(?P<quoted_name>{_NAME})(?P=quote)|{_NAME_START}(?P<name>{_NAME}))"
    rf"{_SEP}(?P<open>[\"'])(?P<value>(?:(?!(?P=open))[^\\]|\\[\s\S]){{1,4096}})(?P=open)")
_BARE_ASSIGNMENT = re.compile(
    rf"{_NAME_START}(?P<name>{_NAME}){_SEP}(?:{_SCHEME})?"
    r"(?P<value>[^\s,;\"']{6,4096})")
#: A name and its separator, for the scan that finds a credential inside the
#: value of a name that is not one (``https:``, ``env:``, ``redirect_uri=``):
#: after such a name the scan resumes right after its separator.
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


Span = tuple[int, int]


def _name(match: re.Match[str]) -> str:
    return match.groupdict().get("quoted_name") or match["name"]


def _assignment_values(pattern: re.Pattern[str], text: str) -> list[Span]:
    """The value of every credential assignment ``pattern`` finds, left to right."""
    return [match.span("value") for match in pattern.finditer(text) if is_credential_name(_name(match))]


def _embedded_values(text: str) -> list[Span]:
    """Credential values found by one left-to-right scan that looks inside other values.

    After a name that is not a credential the scan goes on right after its
    separator. After a credential name's value it goes on after the value,
    unless the value stops inside another credential's name and separator
    (``auth:\\n  password: ...``, ``credentials: DB_PASSWORD="..."``): then
    it goes on at that name, so the value after it is found too. Each search
    starts at or after where the last match ended, and a value is read only
    after a credential name, so every character is scanned a bounded number
    of times.
    """
    spans: list[Span] = []
    position = 0
    while (match := _ASSIGNMENT.search(text, position)) is not None:
        position = match.end()
        if not is_credential_name(_name(match)):
            continue
        value = _QUOTED_VALUE.match(text, position) or _BARE_VALUE.match(text, position)
        if value is None:
            continue
        spans.append(value.span("value"))
        nested = _ASSIGNMENT.match(text, position)
        if nested is None or not is_credential_name(_name(nested)) or value.end("value") > nested.end():
            position = value.end("value")
    return spans


def _replace(text: str, spans: list[Span]) -> str:
    """``text`` with each span, in order, replaced by the marker."""
    out: list[str] = []
    done = 0
    for start, end in spans:
        out += (text[done:start], MARKER)
        done = end
    return "".join(out) + text[done:] if out else text


def _redact_assignments(text: str) -> str:
    """The embedded-credential scan alone, without the passes before it."""
    return _replace(text, _embedded_values(text))


def _merge(spans: list[Span]) -> list[Span]:
    merged: list[list[int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [(start, end) for start, end in merged]


def redact_named(text: str) -> str:
    """``text`` with the value of every named credential replaced.

    After the block pass, three passes each find credential values in the
    same text: quoted assignments, bare assignments and the scan for a
    credential inside another value. Every value any of them finds is
    redacted, so each pass only adds to what the others redact.
    """
    text = _redact_blocks(text)
    found = (_assignment_values(_QUOTED_ASSIGNMENT, text) + _assignment_values(_BARE_ASSIGNMENT, text)
             + _embedded_values(text))
    return _replace(text, _merge(found))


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
