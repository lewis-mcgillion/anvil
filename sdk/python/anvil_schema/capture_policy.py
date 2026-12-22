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

The server applies it from ``anvil_server.policy``, which re-exports this
module. It lives in ``anvil_schema`` so that a recorder sealing a run without
a server (the Claude Code plugin's local mode) applies exactly the policy the
server would, and its recording verifies and imports unchanged. Pure and
in-memory: there is nothing to cancel and no resource to clean up.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterator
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
    # MySQL clients read the password from `MYSQL_PWD`. `pwd` alone is not a
    # credential word: `PWD` and `OLDPWD` hold the working directory.
    "mysql pwd",
})
# Environment variables often glue a prefix onto the credential word with no
# separator, as in `PGPASSWORD` or `MYSQLPASSWD`. A word that *ends* in one of
# these is a credential name too. The list is short on purpose: these words do
# not end ordinary words, so `tokenizer`, `max_tokens`, `secretariat` and
# `passwordless` are kept. `key` and `auth` are not here, because `monkey` and
# `oauth` end in them without naming a credential.
CREDENTIAL_SUFFIXES = ("password", "passwd", "secret", "token")
_WORD_BREAK = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_WORDS = re.compile(r"[A-Za-z0-9]+")


# Every credential name holds one of these, in any letter case: each
# credential word and each word ending in a credential suffix holds one, and
# so does the last word of each credential pair. A name without one is not a
# credential, which one search tells (#500).
_CREDENTIAL_NAME_PARTS = ("auth", "token", "secret", "pass", "credential", "cookie", "key",
                          "bearer", "pwd")
_CREDENTIAL_NAME_PART = re.compile("|".join(_CREDENTIAL_NAME_PARTS), re.IGNORECASE)


def is_credential_key(key: str) -> bool:
    """Whether a payload key names a credential."""
    if _CREDENTIAL_NAME_PART.search(key) is None:
        return False
    words = [word.lower() for word in _WORDS.findall(_WORD_BREAK.sub(" ", key))]
    if any(word in CREDENTIAL_WORDS or word.endswith(CREDENTIAL_SUFFIXES) for word in words):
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
# `name="value"` or `name: 'value'`, as in shell exports and YAML. A quoted
# value may hold spaces but not its own quote or a line break: honouring
# backslash escapes would let one opening quote scan past every later one, so
# each start could cost the full 4096 steps. Without them a value ends at the
# next quote of its kind, and the values a scan tries never overlap.
_QUOTED_VALUE_ASSIGNMENT = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?P<name>{_NAME})(?P<sep>\s{{0,16}}[:=]\s{{0,16}})"
    r"(?:\"(?P<double>[^\"\n]{6,4096})\"|'(?P<single>[^'\n]{6,4096})')")
# `name=value` or `name: value`, as in environment dumps, logs and configs.
_BARE_ASSIGNMENT = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?P<name>{_NAME})(?P<sep>\s{{0,16}}[:=]\s{{0,16}})"
    r"(?P<value>[^\s,;\"']{6,4096})")
# The two rules above skip over every value they match, credential or not, so
# an innocent name hides what its value holds: `https:` swallows
# `//h/p?access_token=...` and `env:` swallows `DB_PASSWORD=...`. A last scan
# over their output finds those. It reads each name and its separator first,
# and a value only after a credential name, so an innocent name consumes
# nothing past its separator. It runs after the other rules and only ever
# replaces more text, so it never keeps what they removed.
_ASSIGNMENT_HEAD = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?P<name>{_NAME})(?P<sep>\s{{0,16}}[:=]\s{{0,16}})")
# Where a name can be: a run of these characters. A head's name is the whole
# run, so it starts where the run does, and no head starts inside another.
_NAME_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-")
_NAME_RUN = re.compile(r"[A-Za-z0-9_.-]*")
_LOWER_NAME_PART = re.compile("|".join(_CREDENTIAL_NAME_PARTS))


def _credential_heads(value: str) -> Iterator[re.Match[str]]:
    """In order, every head `_ASSIGNMENT_HEAD` finds in `value` whose name
    holds a credential name part (`_CREDENTIAL_NAME_PARTS`), and perhaps some
    others (#500).

    Every credential name holds one, and so does every name that is one once
    an encoding's letters are taken off its start (`_encoded_name`). A scan
    that acts only on those names, resuming after each name it reads, finds
    the same ones here as it would by searching for every head: a head's name
    is the whole run of name characters it starts, so no head starts inside
    another. The parts are found in the text in lower case, without stopping
    at every name; each part is taken to the start of its run, and each run is
    read once. Text whose lower case is not as long as it is (`İ`) is
    searched for every head instead.
    """
    lowered = value.lower()
    if len(lowered) != len(value):
        yield from _ASSIGNMENT_HEAD.finditer(value)
        return
    run_end = 0
    for part in _LOWER_NAME_PART.finditer(lowered):
        # The part's last character: a part that overlaps this one and was
        # not found on its own holds it too.
        anchor = part.end() - 1
        if anchor < run_end or value[anchor] not in _NAME_CHARS:
            continue
        run_end = _NAME_RUN.match(value, anchor).end()
        start = anchor
        while start > 0 and anchor - start < 128 and value[start - 1] in _NAME_CHARS:
            start -= 1
        if start > 0 and value[start - 1] in _NAME_CHARS:
            continue  # A run of more than 128 characters is no name.
        if (head := _ASSIGNMENT_HEAD.match(value, start)) is not None:
            yield head


_QUOTED_VALUE = re.compile(r"\"(?P<double>[^\"\n]{6,4096})\"|'(?P<single>[^'\n]{6,4096})'")
_BARE_VALUE = re.compile(r"[^\s,;\"']{6,4096}")
# A query parameter's value (its name follows `?`, `&` or `#`) ends at an `&`
# that starts another parameter, so `?code=...&refresh_token=...&page=2`
# keeps `page=2`. A value straight after `://` is URL userinfo and ends at
# `@`, so the host is kept. When fewer than 6 characters come before the stop,
# the whole bare value is replaced instead: the stop may be part of the
# password.
_QUERY_VALUE = re.compile(rf"(?:[^\s,;\"'&]|&(?!{_NAME}=)){{6,4096}}")
_USERINFO_VALUE = re.compile(r"[^\s,;\"'@]{6,4096}")
# The password in URL userinfo: `scheme://user:password@host`.
_URL_USERINFO = r"(?<![A-Za-z0-9+.-])(?P<prefix>[A-Za-z][A-Za-z0-9+.-]{0,31}://[^/\s:@]{0,256}:)"
_URL_PASSWORD = re.compile(_URL_USERINFO + r"(?P<password>[^/\s@]{1,256})@")
# The same password read to the last `@` before the host (#540), as drivers
# read it, so `P@ssw0rd!@db` is removed whole. It may hold blanks, but then
# no quote or backtick, so it never runs past the string the URL is written
# in, and it may not start with what reads as a port (`localhost:3000 or mail
# a@b`). Neither reading crosses a `/` or a line break. It runs last, over
# the output of every other rule (`_third_stage`): a longer password could
# take in a credential's name whose value runs past the `@`, and run earlier
# it would hide that name from the rules after it.
_URL_PASSWORD_TO_THE_LAST_AT = re.compile(
    _URL_USERINFO + r"(?:(?![0-9]{1,5}(?![0-9A-Za-z@]))[^/\r\n\"'`]{1,256}|[^/\s]{1,256})@")
# The same password holding a `/` (#558), as base64 secrets often do. It
# holds no `@` before its first `/`, so a password the readings above already
# replaced is not read again, and it runs from there to the last `@` before
# the next `/` after its first `@`, so `pa/ss@db/users/@alice` keeps the host.
# It holds no blank, quote, backtick or `]` (an IPv6 host), and may not start
# like a port and path (`host:8080/x@y`), query or fragment. It may start with
# one `/` (`u:/Kq2w==@db`), but not two, which start a URL in a query
# (`?next=https://foo/@user`), and not after a drive letter in a file URL
# (`file://C:/node_modules/@babel`). It runs after
# `_URL_PASSWORD_TO_THE_LAST_AT`, so it only replaces text in that output.
_URL_PASSWORD_HOLDING_A_SLASH = re.compile(
    _URL_USERINFO + r"(?![0-9]{1,5}[/?#]|[?#]|//)(?<![Ff][Ii][Ll][Ee]://[A-Za-z]:)"
    r"[^\s\"'`@\]/]{0,256}/[^\s\"'`@\]]{0,256}(?:@[^\s\"'`\]/]{0,256})?@")
# `Authorization: Basic <base64>`. `Basic` is an ordinary English word, so
# unlike `Bearer` it is only a credential straight after an Authorization
# name (which also covers `Proxy-Authorization`). The name may be a quoted
# subscript, as in `headers["Authorization"] = "Basic ..."`. The scheme is
# kept. The gap after `Basic` is spaces and tabs only, so a bare
# `Authorization: Basic` at the end of a line never reaches into the next line.
_BASIC_AUTHORIZATION = re.compile(
    r"(?i)(?P<prefix>\bauthorization[\"']?\]?\s{0,16}[:=]\s{0,16}[\"']?basic[ \t]{1,16})"
    r"[A-Za-z0-9+/]{4,4096}={0,2}")
# `'name': 'value'`, as in a Python dict repr. The value may use either
# quote, because a repr switches to double quotes for a value holding `'`.
# Like other quoted values it ends at the next quote of its kind on the same
# line, and keeps the 6-character floor. A value the Authorization rule has
# already reduced to `Basic [REDACTED]` is left as it is, so its scheme stays
# readable.
_REDACTED_BASIC = re.compile(rf"(?i)basic[ \t]{{1,16}}{re.escape(MARKER)}")
_REPR_ASSIGNMENT = re.compile(
    rf"'(?P<name>{_NAME})'(?P<sep>\s{{0,16}}:\s{{0,16}})"
    r"(?:\"(?P<double>[^\"\n]{6,4096})\"|'(?P<single>[^'\n]{6,4096})')")
# `\"name\": \"value\"`, a JSON document encoded inside a JSON string and
# then carried in another string. The value ends at the first `\"`; any other
# backslash pair is part of it. As for the JSON pair above, any non-empty
# value is replaced.
_ESCAPED_QUOTED_ASSIGNMENT = re.compile(
    rf'\\"(?P<name>{_NAME})\\"(?P<sep>\s{{0,16}}:\s{{0,16}})'
    r'\\"(?P<value>(?:[^"\\\n]|\\[^"\n]){1,4096})\\"')
# The same pair with a Python string prefix before the value's quote, as in
# an encoded dict repr (`\"password\": b\"…\"`, #524): `b`, `r`, `u`, `f`,
# `rb`, `br`, `fr`, `rf`, in any letter case. The prefix is kept with the
# quotes. Only a credential's head is read on (`_escaped_prefixed_edits`), so
# a value after an innocent name never hides a credential's head. The reading
# runs last in the third stage, on the output of every other rule: a value
# ends at the first `\"`, which may sit inside a later credential's value, so
# run earlier its marker could cover that credential's name and hide it from
# the rules after it.
_STRING_PREFIX = r"(?:[bBfF][rR]?|[rR][bBfF]?|[uU])"
_ESCAPED_PREFIXED_HEAD = re.compile(
    rf'\\"(?P<name>{_NAME})\\"\s{{0,16}}:\s{{0,16}}{_STRING_PREFIX}\\"')
_ESCAPED_VALUE = re.compile(r'(?:[^"\\\n]|\\[^"\n]){1,4096}(?=\\")')
# curl's user flag, `curl -u user:password` (also `-uuser:password`,
# `--user user:password`, `--user=user:password` and combined short flags
# such as `-sSu`), with the argument bare, quoted or partly quoted. `-u` means
# something else to other programs (`docker run -u 1000:1000`), so the flag
# only counts after a `curl` word on the same line: from that word to the next
# line break that does not follow a backslash. Nothing else ends the command,
# not quotes, `;`, `|`, `&`, backticks or prose, so the rule fails closed: a
# `-u` of another command later on the line is redacted too. The user is
# kept; an argument without a `:` names no password and is kept whole.
# In a JSON-encoded string or a repr, a line break or tab before a word is
# the two characters `\n`, `\r` or `\t`. Their letter must not hide the word,
# so a word also starts right after one of them.
_WORD_START = r"(?:(?<![\w-])|(?<=\\[nrt]))"
_CURL = re.compile(_WORD_START + r"curl(?![\w-])", re.IGNORECASE)
# A `curl` word glued to what comes before it. It still starts a word when
# what comes before it ends in a blank or line break written another way
# (`_ENCODED_BREAK_BEFORE`): `\f`, `\v`, `\u000a`, `\x0c` and the like, or an
# ANSI colour code such as ESC `[32m`, raw or encoded. The window it is
# looked for in is bounded, so each `curl` word costs a bounded number of steps.
_ANY_CURL = re.compile(r"curl(?![\w-])", re.IGNORECASE)
_ENCODED_BREAK_BEFORE = re.compile(
    r"(?:\\(?:[nrtfv]|u00(?:0[9a-dA-D]|20)|x(?:0[9a-dA-D]|20))"
    r"|(?:\x1b|\\(?:u001[bB]|x1[bB]|033|e))\[[0-9;]{0,32}m)$")
_ENCODED_BREAK_WINDOW = 48
# A short-flag word whose last flag is `u`. Only curl's flags that take no
# argument may come before it: in `-ou`, `u` is `-o`'s file name. A flag
# starts wherever no word character or dash comes right before it, so a
# quote, bracket, comma or markup does not hide it: `["curl", "-u", ...]`,
# `'-u admin:pw'`, `(-u admin:pw)` and `curl "-u" admin:pw` all count.
_SHORT_USER_FLAG = r"-[#:0-6aBfgGIijJklLMnNOpqRsSvVZ]*u"
_CURL_USER_FLAG = re.compile(
    _WORD_START + r"(?:" + _SHORT_USER_FLAG + r"|--user(?=[=\s\\\"']|$))")
_CURL_PASSWORD_LIMIT = 4096
# An encoded blank or continuation between a flag and its argument: `\n`,
# `\r` or `\t` after any run of backslashes. Each encoding doubles the
# backslashes and adds one for the line break, so a continuation (`\` and a
# line break) is 3 backslashes and `n` encoded once, 6 encoded twice and 12
# encoded three times, and a string may be encoded any number of times. The
# run is read possessively and the scan resumes after it, so it stays linear.
_ENCODED_BLANK = re.compile(r"\\++[nrt]")
# The header line of a YAML block scalar, `name: |` or `name: >-`, whose value
# is the lines below it indented past the name's column. For a list item
# (`- name: |`) that column is after the dash, not before it, and after the
# last dash of a nested list item (`- - name: |`, #540). The header is
# matched here and the lines are walked in `_yaml_block_edits`, without a
# regex.
_YAML_BLOCK_HEADER = re.compile(
    rf"(?m)^(?P<indent>[ \t]{{0,64}}(?:-[ \t]{{1,16}}){{0,64}})(?P<name>{_NAME})[ \t]{{0,16}}:[ \t]{{0,16}}"
    r"[|>][1-9+-]{0,2}[ \t]{0,64}(?:#[^\r\n]{0,1024})?\r?$\n?")


# Each rule of the first stage reports the text it replaces as edits: the
# start and end of a slice of the string it read, and the text that takes the
# slice's place. Edits are in order and do not overlap. `_redact_values`
# applies them, and also carries the nested values found in the input
# (`_nested_value_spans`) through them, so it knows where each one is in every
# rule's output.
_Edit = tuple[int, int, str]


def _apply_edits(value: str, edits: list[_Edit]) -> str:
    if not edits:
        return value
    parts: list[str] = []
    position = 0
    for start, end, replacement in edits:
        parts.append(value[position:start])
        parts.append(replacement)
        position = end
    parts.append(value[position:])
    return "".join(parts)


def _narrowed(value: str, edits: list[_Edit]) -> list[_Edit]:
    """`edits` without the characters each one's slice of `value` and its
    replacement begin and end with (the name and separator a rule keeps, for
    instance), and without the edits that change nothing (a marker replaced
    with itself). They change `value` the same way."""
    narrowed: list[_Edit] = []
    for start, end, replacement in edits:
        edit = _narrowed_edit(start, value[start:end], replacement)
        if edit[0] < edit[1] or edit[2]:
            narrowed.append(edit)
    return narrowed


def _narrowed_edit(start: int, text: str, replacement: str) -> _Edit:
    limit = min(len(text), len(replacement))
    prefix = 0
    while prefix < limit and text[prefix] == replacement[prefix]:
        prefix += 1
    suffix = 0
    while suffix < limit - prefix and text[-1 - suffix] == replacement[-1 - suffix]:
        suffix += 1
    return start + prefix, start + len(text) - suffix, replacement[prefix:len(replacement) - suffix]


def _sub_edits(pattern: re.Pattern[str], replace: Any, value: str) -> list[_Edit]:
    """`pattern.sub(replace, value)` as edits: the same matches, in the same
    order, each giving way to `replace(match)`. A match it returns unchanged
    is no edit."""
    edits: list[_Edit] = []
    for match in pattern.finditer(value):
        replacement = replace(match)
        if replacement != match[0]:
            edits.append((match.start(), match.end(), replacement))
    return edits


def _redact_named(match: re.Match[str]) -> str:
    if not _is_credential_name(match["name"]):
        return match[0]
    quote = '"' if match[0].startswith('"') else ""
    value = f'"{MARKER}"' if quote else MARKER
    return f'{quote}{match["name"]}{quote}{match["sep"]}{value}'


def _redact_repr_value(match: re.Match[str]) -> str:
    quote = '"' if match["double"] is not None else "'"
    held = match["double"] if quote == '"' else match["single"]
    if not _is_credential_name(match["name"]) or _REDACTED_BASIC.fullmatch(held):
        return match[0]
    return f"'{match['name']}'{match['sep']}{quote}{MARKER}{quote}"


def _redact_escaped_value(match: re.Match[str]) -> str:
    if not _is_credential_name(match["name"]):
        return match[0]
    return f'\\"{match["name"]}\\"{match["sep"]}\\"{MARKER}\\"'


def _escaped_prefixed_edits(value: str) -> list[_Edit]:
    """The value of each credential's escaped pair with a prefixed value
    (`_ESCAPED_PREFIXED_HEAD`), read as `_ESCAPED_QUOTED_ASSIGNMENT` reads
    one. A head whose name is not a credential is passed over, and the scan
    resumes at its value's quote; a value that is replaced is consumed. A
    value holds no `\\"`, so each is read at most twice and the scan stays
    linear."""
    edits: list[_Edit] = []
    search_from = 0
    while (head := _ESCAPED_PREFIXED_HEAD.search(value, search_from)) is not None:
        search_from = head.end() - 2
        if not _is_credential_name(head["name"]):
            continue
        if (held := _ESCAPED_VALUE.match(value, head.end())) is None:
            continue
        edits.append((head.end(), held.end(), MARKER))
        search_from = held.end()
    return edits


_QUOTES = "'\""


def _line_end(value: str, start: int) -> int:
    """Where the line that holds `start` ends: its first line break that does
    not follow a backslash (`\\\n` or `\\\r\n` continues it)."""
    while (newline := value.find("\n", start)) >= 0:
        if value[newline - 1:newline] != "\\" and value[newline - 2:newline] != "\\\r":
            return newline
        start = newline + 1
    return len(value)


def _skip_blanks(value: str, index: int, end: int) -> int:
    """The first position from `index` that is not a blank or a continuation.

    In a JSON-encoded string or a repr a blank may be encoded too, as
    `_ENCODED_BLANK` describes.
    """
    while index < end:
        if value[index] in " \t\r":
            index += 1
        elif value.startswith("\\\n", index):
            index += 2
        elif value.startswith("\\\r\n", index):
            index += 3
        elif (encoded := _ENCODED_BLANK.match(value, index, end)) is not None:
            index = encoded.end()
        else:
            break
    return index


def _shell_word(value: str, start: int, end: int) -> tuple[int, int, str, bool]:
    """Read the shell word at `start`, no further than `end`.

    Returns where the word stops, the position of its first literal `:` (-1
    if none), the quote open at that `:`, and whether the word is cut short:
    by a quote still open at `end`, or by the bound of
    `_CURL_PASSWORD_LIMIT` characters after the `:`. Each character is read
    once.
    """
    quote = colon_quote = ""
    colon = -1
    index = start
    while index < end:
        char = value[index]
        if quote == "'":
            if char == "'":
                quote = ""
        elif char == "\\":
            if colon < 0 and value[index + 1:index + 2] == ":":
                colon, colon_quote = index + 1, quote
                end = min(end, colon + 1 + _CURL_PASSWORD_LIMIT)
            index += 3 if value.startswith("\r\n", index + 1) else 2
            continue
        elif quote == '"':
            if char == '"':
                quote = ""
        elif char in " \t\r\n":
            return index, colon, colon_quote, False
        elif char in _QUOTES:
            quote = char
        if char == ":" and colon < 0:
            colon, colon_quote = index, quote
            end = min(end, colon + 1 + _CURL_PASSWORD_LIMIT)
        index += 1
    stop = min(index, end)
    cut = bool(quote) or (colon >= 0 and stop == colon + 1 + _CURL_PASSWORD_LIMIT)
    return stop, colon, colon_quote, cut


def _closes_before_end(password: str) -> bool:
    """Whether the quote that opens `password` closes before its last character."""
    opened, index = password[0], 1
    while index < len(password) - 1:
        if opened == '"' and password[index] == "\\":
            index += 2
            continue
        if password[index] == opened:
            return True
        index += 1
    return index >= len(password)


def _password_replacement(password: str, quote: str) -> str:
    """The marker, with the quotes that keep the password's word balanced.

    `quote` is the quote open at the `:`. A password that is one quoted
    string of its own, as in `admin:'s3cr3t pass'`, keeps its quotes.
    """
    if quote:
        return f"{MARKER}{quote}"
    opened = password[:1]
    if (opened in _QUOTES and len(password) > 1 and password[-1] == opened
            and not _closes_before_end(password)):
        return f"{opened}{MARKER}{opened}"
    return MARKER


def _next_curl(value: str, start: int) -> re.Match[str] | None:
    """The next `curl` word from `start`: one `_CURL` matches, or one glued
    to an encoded blank or ANSI code (`_ENCODED_BREAK_BEFORE`)."""
    while (curl := _ANY_CURL.search(value, start)) is not None:
        if (_CURL.match(value, curl.start()) is not None
                or _ENCODED_BREAK_BEFORE.search(
                    value, max(0, curl.start() - _ENCODED_BREAK_WINDOW), curl.start())):
            return curl
        start = curl.end()
    return None


# A curl command written as an argv list over several lines: a JSON array
# with `"curl"` as one of its strings, or a YAML block list with `curl` as
# one of its items. Its flags and their arguments are on later lines, so the
# command runs on past the line the `curl` word is on: a JSON array to the
# end of the line of the `]` that closes it (`_json_argv_close`), a YAML list
# over the item lines that follow. In a YAML list, a flag's argument is the
# next item.
_JSON_ARGV_BEFORE = re.compile(r"[\[,][ \t\r\n]{0,64}\"$")
_YAML_ARGV_LINE = re.compile(r"(?m)^[ \t]{0,64}-[ \t]{1,16}[\"']?$")
_YAML_ARGV_REST = re.compile(r"[\"']?[ \t]{0,64}\r?$", re.MULTILINE)
_YAML_ITEM = re.compile(r"\r?\n[ \t]{0,64}-[ \t]{1,16}")


# Between the strings of a JSON argv list: anything but a quote or a bracket
# (`,`, blanks, and bare items such as numbers). Inside a string: anything but
# a quote or a backslash, which escapes the character after it.
_JSON_ARGV_BETWEEN = re.compile(r'[^"\[\]{]*')
_JSON_ARGV_IN_STRING = re.compile(r'[^"\\]*')


def _json_argv_close(value: str, index: int, markers: bool = False) -> tuple[int, int]:
    """The `]` that closes the JSON argv list whose strings run on from
    `index`, and where the scan stopped.

    Strings are skipped whole, reading `\\"` as an escaped quote, so a `]` in
    an earlier argument (`"[1,2]"`) or in a `[REDACTED]` marker does not end
    the list. With `markers`, a marker between strings, where an earlier
    stage replaced a bare item, is skipped whole too: only the flow-list pass
    (#498) asks for that, so where #497's JSON reading in `_late_curl_edits`
    ends a list, and resumes its scan, is as before #498. The first is -1 when
    the list is not closed: a string is left open, or another `[` or `{`
    outside a string means the list is not a flat argv list. Each character
    is read once.
    """
    length = len(value)
    while True:
        index = _JSON_ARGV_BETWEEN.match(value, index).end()
        if index >= length:
            return -1, length
        if value[index] == "]":
            return index, index
        if markers and value.startswith(MARKER, index):
            index += len(MARKER)
            continue
        if value[index] != '"':
            return -1, index
        index += 1
        while True:
            index = _JSON_ARGV_IN_STRING.match(value, index).end()
            if index >= length:
                return -1, length
            if value[index] == '"':
                index += 1
                break
            index += 2


# What may follow a `curl` word in an argv list: its closing quote, or the end
# of its line.
_ARGV_AFTER_CURL = frozenset("\"' \t\r\n") | {""}


# A curl command written as a YAML flow list on one line or several,
# `[curl, -u, admin:pw]` or `args: ['sudo', 'curl', --user, "admin:pw"]`
# (#498): a bare or single-quoted `curl` item after the list's `[`, and
# perhaps some earlier items, with a `,` after it, perhaps after blanks. A double-quoted `"curl"`
# is a JSON argv list (`_JSON_ARGV_BEFORE`). The list ends at the `]` that
# closes it, found as for a JSON list (`_json_argv_close`), and a flag's
# argument is the next item (`_flow_flag_edits`).
_FLOW_ARGV_BEFORE = re.compile(r"\[(?:[^\[\]{}\n]{0,64},)?[ \t\r\n]{0,64}'?$")
_FLOW_ARGV_AFTER = re.compile(r"'?[ \t]{0,64},")


class _ArgvEnds:
    """Where a curl command written as an argv list ends (`_JSON_ARGV_BEFORE`,
    `_YAML_ARGV_LINE`, `_FLOW_ARGV_BEFORE`), or None when the `curl` word is
    not in such a list.

    `curl` words are asked about in increasing order. A list's closing `]`
    (`_json_argv_close`) is searched for once and remembered, and when there
    is none the search is not repeated. When the list is not closed, the
    first `]` after the `curl` word ends it, as before #497, and a later
    `curl` word the failed scan read past goes straight to that fallback. A
    YAML block list's lines are walked once, and the caller resumes after
    them. So the whole string is read a bounded number of times.
    """

    def __init__(self, value: str, markers: bool = False) -> None:
        self.value = value
        self.markers = markers
        self.bracket = -1
        self.scanned = -1

    def _bracket(self, end: int, scan_from: int) -> int:
        """The `]` that ends the list whose `curl` word ends at `end`, or the
        string's length when there is none."""
        value = self.value
        if self.bracket < end and self.bracket != len(value):
            found = -1
            if end >= self.scanned:
                found, self.scanned = _json_argv_close(value, scan_from, self.markers)
            if found < 0:
                found = value.find("]", end)
            self.bracket = len(value) if found < 0 else found
        return self.bracket

    def flow(self, curl: re.Match[str]) -> int | None:
        """The `]` that ends the YAML flow list the `curl` word is an item of,
        or None when it is not one (`_FLOW_ARGV_BEFORE`)."""
        value, start, end = self.value, curl.start(), curl.end()
        if (_FLOW_ARGV_AFTER.match(value, end) is None
                or _FLOW_ARGV_BEFORE.search(value, max(0, start - 140), start) is None):
            return None
        bracket = self._bracket(end, end)
        return None if bracket == len(value) else bracket

    def __call__(self, curl: re.Match[str], line_end: int) -> tuple[int, bool] | None:
        value, start, end = self.value, curl.start(), curl.end()
        if value[end:end + 1] not in _ARGV_AFTER_CURL:
            return None
        if (value[end:end + 1] == '"' and _JSON_ARGV_BEFORE.search(
                value, max(0, start - 70), start) is not None):
            if self._bracket(end, end + 1) == len(value):
                return None
            return max(line_end, _line_end(value, self.bracket)), False
        line_start = value.rfind("\n", max(0, start - 82), start) + 1
        if ((line_start or start <= 82)
                and _YAML_ARGV_LINE.fullmatch(value, line_start, start) is not None
                and _YAML_ARGV_REST.match(value, end) is not None):
            item_end = line_end
            while (item := _YAML_ITEM.match(value, item_end)) is not None:
                item_end = _line_end(value, item.end())
            return item_end, True
        return None


def _curl_user_edits(value: str) -> list[_Edit]:
    """Replace the password in every curl `-u user:password` argument.

    Each line from a `curl` word to its end is searched once for user flags,
    each flag's argument is read once by `_shell_word`, and the search for the
    next `curl` resumes at the end of the line, so the scan stays linear.
    """
    edits: list[_Edit] = []
    search_from = 0
    while (curl := _CURL.search(value, search_from)) is not None:
        line_end = _line_end(value, curl.end())
        edits.extend(_user_flag_edits(value, curl.end(), line_end, False))
        search_from = line_end
    return edits


def _user_flag_edits(value: str, index: int, line_end: int, yaml_list: bool) -> list[_Edit]:
    """The edits for every user flag from `index` to `line_end`, the end of a
    curl command. In a YAML list (`yaml_list`) a flag's argument is the next
    item."""
    edits: list[_Edit] = []
    while (flag := _CURL_USER_FLAG.search(value, index, line_end)) is not None:
        if value[flag.end():flag.end() + 1] == "=":
            value_start = flag.end() + 1
        else:
            value_start = _skip_blanks(value, flag.end(), line_end)
            if yaml_list and (item := _YAML_ITEM.match(value, value_start, line_end)):
                value_start = item.end()
        word_end, colon, colon_quote, cut = _shell_word(value, value_start, line_end)
        index = max(word_end, flag.end())
        if colon < 0 or not value[colon + 1:word_end].strip(_QUOTES):
            continue
        edits.append((colon + 1, word_end, MARKER if cut else
                      _password_replacement(value[colon + 1:word_end], colon_quote)))
    return edits


# Between a flag and its argument in a flow list: the quote that closes the
# flag's item, and a `,` with blanks or line breaks around it.
_FLOW_ITEM_GAP = re.compile(r"[\"']?[ \t\r\n]{0,64},[ \t\r\n]{0,64}")
_FLOW_BARE_ITEM = re.compile(r"[^,]*")
# A user flag in a flow list, where a `,` may also end the `--user` item.
_FLOW_USER_FLAG = re.compile(
    _WORD_START + r"(?:" + _SHORT_USER_FLAG + r"|--user(?=[=\s\\\"',]|$))")
_FLOW_BLANKS = " \t\r\n"


def _flow_item_end(value: str, start: int, end: int, quote: str) -> int:
    """Where the flow list item whose text starts at `start` ends, no further
    than `end`, the list's closing `]`.

    A double-quoted item (`quote`) ends at its closing quote, reading `\\`
    escapes as #497's JSON lists do, and a single-quoted one at a `'` that is
    not part of a `''` pair. A quoted item that is not closed runs to `end`.
    A bare item ends at the next `,`, without the blanks before it. Each
    character is read once.
    """
    if quote == '"':
        index = start
        while True:
            index = _JSON_ARGV_IN_STRING.match(value, index, end).end()
            if index >= end or value[index] == '"':
                return min(index, end)
            index += 2
    if quote == "'":
        index = start
        while (closing := value.find("'", index, end)) >= 0:
            if closing + 1 < end and value[closing + 1] == "'":
                index = closing + 2
                continue
            return closing
        return end
    stop = _FLOW_BARE_ITEM.match(value, start, end).end()
    while stop > start and value[stop - 1] in _FLOW_BLANKS:
        stop -= 1
    return stop


def _flow_flag_edits(value: str, index: int, end: int) -> list[_Edit]:
    """The edits for every user flag from `index` to `end`, the `]` that ends
    a curl command written as a flow list (#498).

    A flag's argument is the next item, after a `,`, or the rest of the
    flag's own item (`-uadmin:pw`, `--user=admin:pw`, `"-u admin:pw"`). The
    password runs from the item's first `:` to its end (`_flow_item_end`),
    and its quotes and the items after it are kept. A password an earlier
    stage replaced already is skipped. The scan resumes after each item, so
    each character is read a bounded number of times.
    """
    edits: list[_Edit] = []
    while (flag := _FLOW_USER_FLAG.search(value, index, end)) is not None:
        before = value[flag.start() - 1:flag.start()]
        quote = before if before and before in _QUOTES else ""
        if value[flag.end():flag.end() + 1] == "=":
            start = flag.end() + 1
        elif (gap := _FLOW_ITEM_GAP.match(value, flag.end(), end)) is not None:
            start, quote = gap.end(), ""
        else:
            start = _skip_blanks(value, flag.end(), end)
        if not quote and value[start:start + 1] in _QUOTES_AT and start < end:
            quote, start = value[start], start + 1
        item_end = _flow_item_end(value, start, end, quote)
        index = max(item_end, flag.end())
        colon = value.find(":", start, item_end)
        if colon < 0 or not value[colon + 1:item_end].strip(_FLOW_BLANKS):
            continue
        if value.startswith(MARKER, colon + 1):
            index = colon + 1 + len(MARKER)
            continue
        edits.append((colon + 1, item_end, MARKER))
    return edits


def _late_curl_edits(value: str) -> list[_Edit]:
    """The curl commands `_curl_user_edits` does not read (#496), for the
    third stage of `_redact_values`: a `curl` word glued to an encoded blank
    or an ANSI code (`_next_curl`), and a command written as an argv list over
    several lines (`_ArgvEnds`). Other curl commands are skipped, as the first
    stage read them already. The scan resumes after each command, so it
    stays linear.
    """
    edits: list[_Edit] = []
    search_from = 0
    argv_ends = _ArgvEnds(value)
    while (curl := _next_curl(value, search_from)) is not None:
        line_end = _line_end(value, curl.end())
        argv = argv_ends(curl, line_end)
        if argv is not None:
            edits.extend(_user_flag_edits(value, curl.end(), *argv))
            line_end = argv[0]
        elif _CURL.match(value, curl.start()) is None:
            edits.extend(_user_flag_edits(value, curl.end(), line_end, False))
        search_from = line_end
    return edits


def _flow_list_edits(value: str) -> list[_Edit]:
    """The curl commands written as a YAML flow list (#498,
    `_ArgvEnds.flow`), for the third stage of `_redact_values`. It runs over
    the output of `_late_curl_edits`, with its own `_ArgvEnds`, which skips
    the markers that scan wrote (`_json_argv_close`), so the commands that
    scan reads are read as before. The scan resumes after each
    list, and each list's `]` is found as `_ArgvEnds` describes, so it stays
    linear.
    """
    edits: list[_Edit] = []
    search_from = 0
    argv_ends = _ArgvEnds(value, markers=True)
    while (curl := _CURL.search(value, search_from)) is not None:
        search_from = curl.end()
        if (bracket := argv_ends.flow(curl)) is not None:
            edits.extend(_flow_flag_edits(value, curl.end(), bracket))
            search_from = bracket
    return edits


def _redact_quoted_value(match: re.Match[str]) -> str:
    if not _is_credential_name(match["name"]):
        return match[0]
    quote = '"' if match["double"] is not None else "'"
    return f'{match["name"]}{match["sep"]}{quote}{MARKER}{quote}'


def _value_end(value: str, start: int, before: str) -> int | None:
    """Where the bare credential value starting at `start` ends, if it has one."""
    if before.endswith("://"):
        stopped = _USERINFO_VALUE.match(value, start)
    elif before[-1:] in ("?", "&", "#"):
        stopped = _QUERY_VALUE.match(value, start)
    else:
        stopped = None
    if stopped is not None:
        return stopped.end()
    bare = _BARE_VALUE.match(value, start)
    return None if bare is None else bare.end()


def _hidden_assignment_edits(value: str, heads: list[int] | None = None) -> list[_Edit]:
    """Replace the value after every credential name, including names that
    sit inside an innocent assignment's value.

    Each name start is tried once: an innocent name resumes the scan after its
    separator, and a credential resumes it after the value it replaced, so a
    name inside that value goes with it. A name, a separator and a value are
    each bounded and a value is read at most twice, so every position costs a
    bounded number of steps and the scan stays linear.

    When `heads` is given, the start of every name the third stage may read
    differently is added to it: a credential name with a quote after it, or a
    name glued to an encoded break (`_encoded_name`). `_redact_values` uses
    them when this rule makes no edit, and so leaves the string as it is.
    """
    edits: list[_Edit] = []
    search_from = 0
    for head in _credential_heads(value):
        if head.start() < search_from:
            continue
        search_from = head.end()
        if not _is_credential_name(head["name"]):
            if (heads is not None and value[head.start() - 1:head.start()] in _ENCODED_NAME_AFTER
                    and _encoded_name(value, head)):
                heads.append(head.start())
            continue
        if heads is not None and value[head.end():head.end() + 1] in _QUOTES_AT:
            heads.append(head.start())
        if (quoted := _QUOTED_VALUE.match(value, head.end())) is not None:
            quote = '"' if quoted["double"] is not None else "'"
            replacement, end = f"{quote}{MARKER}{quote}", quoted.end()
        elif (bare_end := _value_end(value, head.end(),
                                     value[max(0, head.start() - 3):head.start()])) is not None:
            replacement, end = MARKER, bare_end
        else:
            continue
        edits.append((head.end(), end, replacement))
        search_from = end
    return edits


def _yaml_block_edits(value: str) -> list[_Edit]:
    """Replace the lines of a credential-named YAML block scalar.

    The block is every following line that is blank or indented past the
    column where the name starts, which for a list item is after the dash.
    Trailing blank lines stay outside it. The 6-character floor counts the
    value's characters: each line without its indentation, trailing spaces or
    line break. Each scan resumes after the lines it walked, and an innocent
    header walks none, so every line is read a bounded number of times.
    """
    edits: list[_Edit] = []
    search_from = 0
    while (header := _YAML_BLOCK_HEADER.search(value, search_from)) is not None:
        search_from = header.end()
        if not header[0].endswith("\n") or not _is_credential_name(header["name"]):
            continue
        cursor = end = header.end()
        content_indent = None
        characters = 0
        while cursor < len(value):
            newline = value.find("\n", cursor)
            line_end = len(value) if newline == -1 else newline + 1
            line = value[cursor:line_end].rstrip("\r\n")
            body = line.lstrip(" \t")
            if body:
                lead = line[:len(line) - len(body)]
                if len(lead) <= len(header["indent"]):
                    break
                if content_indent is None:
                    content_indent = lead
                characters += len(body.rstrip(" \t"))
                end = line_end
            cursor = line_end
        search_from = max(search_from, end)
        if content_indent is None or characters < 6:
            continue
        block = value[header.end():end]
        ending = block[len(block.rstrip("\r\n")):]
        edits.append((header.end(), end, f"{content_indent}{MARKER}{ending}"))
    return edits

# PEM private-key blocks are matched in two steps rather than with one
# `BEGIN[\s\S]*?END` regex. That regex rescans to the end of the string for
# every unterminated header, so a payload of repeated headers costs quadratic
# time on the event loop. Here each header looks for its footer once, and if
# the first header has no footer then no later one can either, so the scan
# stops: the whole string is read a bounded number of times.
_PRIVATE_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
_PRIVATE_KEY_END = re.compile(r"-----END [A-Z ]*PRIVATE KEY-----")


def _private_key_edits(value: str) -> list[_Edit]:
    edits: list[_Edit] = []
    position = 0
    while (begin := _PRIVATE_KEY_BEGIN.search(value, position)) is not None:
        end = _PRIVATE_KEY_END.search(value, begin.end())
        if end is None:
            break
        edits.append((begin.start(), end.end(), MARKER))
        position = end.end()
    return edits


def _marker(match: re.Match[str]) -> str:
    return MARKER


# The first stage of `_redact_values`: every rule as it ran before #484, in the
# same order, each reading the previous one's output. Private keys are removed
# after the token patterns and before the named credentials, the order the
# single-regex version applied them in. Each rule gives the same result as
# before; it reports it as edits (`_Edit`) so that `_redact_values` can follow
# the nested values through it. The one change since is that the curl rule
# skips an encoded blank after any run of backslashes (`_ENCODED_BLANK`).
_FIRST_STAGE = (
    *(functools.partial(_sub_edits, pattern, _marker) for pattern in CREDENTIAL_VALUES),
    _private_key_edits,
    functools.partial(_sub_edits, _BASIC_AUTHORIZATION,
                      lambda match: f"{match['prefix']}{MARKER}"),
    _curl_user_edits,
    functools.partial(_sub_edits, _REPR_ASSIGNMENT, _redact_repr_value),
    functools.partial(_sub_edits, _ESCAPED_QUOTED_ASSIGNMENT, _redact_escaped_value),
    _yaml_block_edits,
    functools.partial(_sub_edits, _QUOTED_ASSIGNMENT, _redact_named),
    functools.partial(_sub_edits, _QUOTED_VALUE_ASSIGNMENT, _redact_quoted_value),
    functools.partial(_sub_edits, _BARE_ASSIGNMENT, _redact_named),
    functools.partial(_sub_edits, _URL_PASSWORD, lambda match: f"{match['prefix']}{MARKER}@"),
    _hidden_assignment_edits,
)


def _as_text_rule(rule: Any) -> Any:
    """A rule of `_FIRST_STAGE` as a function from text to text, for text
    with no nested value to follow: `pattern.sub` itself for a regex rule,
    which gives the same text as its edits applied."""
    if isinstance(rule, functools.partial) and rule.func is _sub_edits:
        pattern, replace = rule.args
        return functools.partial(pattern.sub, replace)
    return lambda value: _apply_edits(value, rule(value))


# `_FIRST_STAGE` without its last rule, `_hidden_assignment_edits`, as text
# functions. `_redact_values` runs these when it has no nested value to follow,
# and the last rule as edits, to know whether it made one.
_FIRST_STAGE_TEXT = tuple(_as_text_rule(rule) for rule in _FIRST_STAGE[:-1])


# The second stage of `_redact_values` (#484). It runs over the first stage's
# output and only replaces more text with the marker, so it keeps every
# redaction the first stage made: interleaving these readings with the first
# stage's rules let a longer value take in a later credential's name and keep
# its secret.
#
# A single-quoted value read with `''`, the YAML and SQL escape for one `'`.
# It may hold spaces and `''` pairs, but not a line break. The pairs are read
# possessively, so a value ends at the first `'` that is not part of a pair
# and is never cut short at an escape. Its length counts each `''` as the one
# character it stands for: from 6 to 4096 of them. When it does not end that
# way (no closing quote before the line ends, or 4097 or more characters),
# where the value ends cannot be told, so it fails closed: `unclosed` runs to
# the end of the line. Every match that starts reads its value at most twice
# and is then consumed, and a value that fails is under 6 characters, so the
# scan stays linear.
_SINGLE_QUOTED = (r"'(?:(?P<single>(?:[^'\n]|''){6,4096}+)'(?!')"
                  r"|(?P<unclosed>(?:[^'\n]|''){6,4096}+[^\n]*))")
# `name: '…'` and `'name': '…'` (a dict repr) with that reading.
_DOUBLED_QUOTE_ASSIGNMENT = re.compile(
    rf"(?<![A-Za-z0-9_.-])(?P<name>{_NAME})(?P<sep>\s{{0,16}}[:=]\s{{0,16}})" + _SINGLE_QUOTED)
_DOUBLED_QUOTE_REPR_ASSIGNMENT = re.compile(
    rf"'(?P<name>{_NAME})'(?P<sep>\s{{0,16}}:\s{{0,16}})" + _SINGLE_QUOTED)
_DOUBLED_QUOTE_VALUE = re.compile(_SINGLE_QUOTED)
# A credential's value may itself be another assignment whose value is quoted:
# `api_key: token='…'` or `api_key: k: "…"`. Read as a bare value it stops at
# the quote and leaves the quoted secret after it. Such values are found in
# the input (`_nested_value_spans`): the nested head is a run of bare
# characters (`_BARE_RUN`) that ends in a separator, then at most 16 spaces or
# tabs (`_BLANKS`), and its value is read by `_nested_value_end`.
_NESTED_QUOTED_VALUE = re.compile(r"'(?:[^'\n]|''){0,4096}+'(?!')|\"[^\"\n]{0,4096}\"")
_BARE_RUN = re.compile(r"[^\s,;\"']*")
_BLANKS = re.compile(r"[ \t]{0,16}")
# The nested-value scan and the second stage read names again, so they
# remember recent answers.
_is_credential_name = functools.lru_cache(maxsize=1024)(is_credential_key)


def _quoted_marker(match: re.Match[str]) -> str:
    """The marker in place of a quoted value, keeping its quotes.

    A single-quoted value with no clear end (`_SINGLE_QUOTED`) runs to the end
    of the line, so only its opening quote is kept, and the `\\r` of a `\\r\\n`
    line break.
    """
    if match.groupdict().get("unclosed") is not None:
        return f"'{MARKER}" + ("\r" if match["unclosed"].endswith("\r") else "")
    quote = '"' if match.groupdict().get("double") is not None else "'"
    return f"{quote}{MARKER}{quote}"


def _redact_doubled_quote_value(match: re.Match[str]) -> str:
    if not _is_credential_name(match["name"]):
        return match[0]
    return f'{match["name"]}{match["sep"]}{_quoted_marker(match)}'


def _redact_doubled_quote_repr_value(match: re.Match[str]) -> str:
    held = match["single"] if match["single"] is not None else match["unclosed"]
    if not _is_credential_name(match["name"]) or _REDACTED_BASIC.fullmatch(held.rstrip("\r")):
        return match[0]
    return f"'{match['name']}'{match['sep']}{_quoted_marker(match)}"


class _LineEnds:
    """Where the line holding a position ends, before its `\\n` or `\\r\\n`.

    Positions are asked for in increasing order, and the last line break
    found is remembered, so the whole string is searched once.
    """

    def __init__(self, value: str) -> None:
        self.value = value
        self.newline = -1

    def __call__(self, start: int) -> int:
        if self.newline < start:
            found = self.value.find("\n", start)
            self.newline = len(self.value) if found < 0 else found
        newline = self.newline
        if newline < len(self.value) and newline - 1 >= start and self.value[newline - 1] == "\r":
            return newline - 1
        return newline


def _nested_value_end(value: str, quote: int, line_end: _LineEnds) -> int:
    """Where a quoted value nested in a credential's value ends.

    The value opens at `quote`. It ends at its closing quote when a blank, `,`,
    `;` or the end of the string follows that quote. Otherwise (no closing
    quote on the line, or more text glued after it) where it ends cannot be
    told, and it fails closed: the value runs to the end of the line.
    """
    closed = _NESTED_QUOTED_VALUE.match(value, quote)
    if closed is not None and (closed.end() == len(value) or value[closed.end()] in " \t\r\n,;"):
        return closed.end()
    return max(line_end(quote), quote + 1)


# What follows a quote that closes a field of a JSON document or a repr: the
# `,` before the next field, a closing bracket, or the end of the string.
_CLOSING_QUOTE_FOLLOWERS = frozenset(",)]}") | {""}


class _QuoteCounts:
    """How many of a quote character a line holds before a position.

    Positions are asked for in increasing order, and each character is
    counted once, so the whole string is read once.
    """

    def __init__(self, value: str) -> None:
        self.value = value
        self.position = 0
        self.counts = {"'": 0, '"': 0}

    def __call__(self, position: int, quote: str) -> int:
        value = self.value
        start = self.position
        newline = value.rfind("\n", start, position)
        if newline >= 0:
            start = newline + 1
            self.counts = {"'": 0, '"': 0}
        for char in self.counts:
            self.counts[char] += value.count(char, start, position)
        self.position = position
        return self.counts[quote]


def _closes_an_outer_value(value: str, head: re.Match[str], run_end: int, quote: int,
                           quote_counts: _QuoteCounts) -> bool:
    """Whether the quote after a nested head closes the value the credential
    name sits in, rather than opening a nested value (#496).

    A base64 value ends in `=` padding, so in `{"auth": "token=YWJj=", "note":
    "…"}` the bare run `YWJj=` reads as a nested head and the `"` after it as
    the nested value's opening quote. It is the closing quote of the outer
    value when the run has more than `=` in it, the quote comes straight after
    the `=`, a `,`, a closing bracket or the end of the string follows it
    (`_CLOSING_QUOTE_FOLLOWERS`), and the line holds an odd number of that
    quote before the credential name.
    """
    return (quote == run_end and value[run_end - 1] == "="
            and value[quote + 1:quote + 2] in _CLOSING_QUOTE_FOLLOWERS
            and value[head.end():run_end].rstrip("=") != ""
            and quote_counts(head.start(), value[quote]) % 2 == 1)


def _nested_value_spans(value: str) -> list[tuple[int, int]]:
    """Where the input holds a quoted value nested in a credential's value.

    After a credential name and its separator (`api_key: `), a nested head is
    a run of bare characters that ends in `:` or `=` (`token=`, `k:`), with at
    most 4096 characters before that separator, and a quote after at most 16
    spaces or tabs. The value is read by `_nested_value_end`: to its closing
    quote, or, when its end cannot be told, to the end of the line. Each span
    runs from the end of the credential's separator to the end of the value,
    so it holds the nested head and the value, and it must be 6 or more
    characters long, so `api_key: k=''` is kept. Spans are in order and do not
    overlap.

    Every name and separator is read once. A nested head's bare characters
    form one run, which is read once however many names start in it, and a
    span found is consumed, so the scan stays linear.
    """
    spans: list[tuple[int, int]] = []
    line_end = _LineEnds(value)
    quote_counts = _QuoteCounts(value)
    run_end = -1
    search_from = 0
    for head in _credential_heads(value):
        if head.start() < search_from:
            continue
        search_from = head.end()
        if not _is_credential_name(head["name"]):
            continue
        if head.end() >= run_end:
            run_end = _BARE_RUN.match(value, head.end()).end()
        if not (head.end() < run_end <= head.end() + 4097 and value[run_end - 1] in ":="):
            continue
        quote = _BLANKS.match(value, run_end).end()
        if value[quote:quote + 1] not in ("'", '"'):
            continue
        if _closes_an_outer_value(value, head, run_end, quote, quote_counts):
            # The credential's value is the run, `=` padding and all. It is
            # still followed as a nested value, so it goes whatever the
            # first stage rewrites around it.
            spans.append((head.end(), run_end))
            search_from = run_end
            continue
        end = _nested_value_end(value, quote, line_end)
        if end - head.end() < 6:
            continue
        spans.append((head.end(), end))
        search_from = end
    return spans


def _map_spans(spans: list[tuple[int, int]], edits: list[_Edit]) -> list[tuple[int, int]]:
    """Where `spans` of a string are once `edits` are applied to it.

    Text outside the edits moves by what the edits before it add or remove.
    A span that starts or ends inside an edit grows to hold all of that
    edit's replacement, so every character of the span is either still in it
    or was replaced. Spans that come to touch or overlap are merged. Both
    lists are in order, and each is walked once.
    """
    mapped: list[tuple[int, int]] = []
    index = shift = 0
    for start, end in spans:
        while index < len(edits) and edits[index][1] <= start:
            edit_start, edit_end, replacement = edits[index]
            shift += len(replacement) - (edit_end - edit_start)
            index += 1
        new_start = (edits[index][0] if index < len(edits) and edits[index][0] < start
                     else start) + shift
        while index < len(edits) and edits[index][1] <= end:
            edit_start, edit_end, replacement = edits[index]
            shift += len(replacement) - (edit_end - edit_start)
            index += 1
        if index < len(edits) and edits[index][0] < end:
            new_end = edits[index][0] + shift + len(edits[index][2])
        else:
            new_end = end + shift
        if mapped and new_start <= mapped[-1][1]:
            mapped[-1] = (mapped[-1][0], max(mapped[-1][1], new_end))
        else:
            mapped.append((new_start, new_end))
    return mapped


def _replace_spans(value: str, spans: list[tuple[int, int]]) -> str:
    return _apply_edits(value, _replace_span_edits(value, spans))


def _replace_span_edits(value: str, spans: list[tuple[int, int]]) -> list[_Edit]:
    """Replace each span with the marker, or with nothing when a marker is
    already right before or after it."""
    return [(start, end, "" if value.endswith(MARKER, 0, start) or value.startswith(MARKER, end)
             else MARKER) for start, end in spans]


def _redact_doubled_quote_hidden_assignments(value: str,
                                             heads: list[int] | None = None) -> str:
    return _apply_edits(value, _doubled_quote_hidden_assignment_edits(value, heads))


def _doubled_quote_hidden_assignment_edits(value: str,
                                           heads: list[int] | None = None) -> list[_Edit]:
    """`_hidden_assignment_edits` with the second stage's reading: a
    single-quoted value read with `''` as an escape (`_SINGLE_QUOTED`).

    Each name start is tried once: an innocent name resumes the scan after its
    separator, and a credential resumes it after the value it replaced. A
    name, a separator and a value are each bounded, and a value is read a
    bounded number of times: once as a quoted value and once as a bare value.
    A value that runs to the end of its line is consumed with it. So the scan
    stays linear.

    When `heads` is given, the position in the result of every name the
    third stage may read differently is added to it, so the third stage need
    not look for names again: a name glued to an encoded break
    (`_encoded_name`), and a credential name with a quote after it, unless
    the third stage reads its value the same way (`_read_the_same_strictly`).
    """
    edits: list[_Edit] = []
    position = search_from = written = 0
    for head in _credential_heads(value):
        if head.start() < search_from:
            continue
        search_from = head.end()
        if not _is_credential_name(head["name"]):
            if (heads is not None and value[head.start() - 1:head.start()] in _ENCODED_NAME_AFTER
                    and _encoded_name(value, head)):
                heads.append(written + head.start() - position)
            continue
        quoted = _DOUBLED_QUOTE_VALUE.match(value, head.end())
        if (heads is not None and value[head.end():head.end() + 1] in _QUOTES_AT
                and not _read_the_same_strictly(value, head.end(), quoted)):
            heads.append(written + head.start() - position)
        if quoted is not None:
            replacement, end = _quoted_marker(quoted), quoted.end()
        elif (bare_end := _value_end(value, head.end(),
                                     value[max(0, head.start() - 3):head.start()])) is not None:
            replacement, end = MARKER, bare_end
        else:
            continue
        edits.append((head.end(), end, replacement))
        written += head.end() - position + len(replacement)
        position = search_from = end
    return edits


def _redact_doubled_quotes(value: str, heads: list[int] | None = None,
                           steps: list[list[_Edit]] | None = None) -> str:
    """The second stage of `_redact_values`, over the first stage's output.

    Both assignment readings start their value with a `'`, so text without
    one skips them. `heads` is passed to the last scan, and `steps` to
    `_edited`.
    """
    if "'" in value:
        value = _edited(value, _sub_edits(
            _DOUBLED_QUOTE_REPR_ASSIGNMENT, _redact_doubled_quote_repr_value, value), steps)
        value = _edited(value, _sub_edits(
            _DOUBLED_QUOTE_ASSIGNMENT, _redact_doubled_quote_value, value), steps)
    return _edited(value, _doubled_quote_hidden_assignment_edits(value, heads), steps)


# The third stage of `_redact_values` (#496). Like the second, it runs over
# the previous stage's output and only replaces more text with the marker, so
# it never keeps what an earlier stage removed. Its first part is a scan for
# credential names, as `_hidden_assignment_edits` does, that reads a
# credential's quoted value more strictly than the earlier stages
# (`_STRICT_QUOTED_VALUE`):
#
# * A value ends at a quote that a blank, the end of the string, a character
#   that ends a field, word or sentence, the other quote or a marker follows
#   (`_quote_end`). Text glued after the quote (`password='abcdef'ghi`)
#   leaves where the value ends unclear, so the value runs to the end of its
#   line, as an unclosed one does.
# * A double-quoted value honours backslash escapes, so `\"` does not end it,
#   and one of 6 or more characters with no clear end runs to the end of its
#   line.
# * A single-quoted value honours `''`, and an apostrophe between a letter or
#   digit and a letter (`it's`) does not end it either. A value read through
#   such an apostrophe has a floor of 12 characters, not 6, so a short phrase
#   such as `token: 'it's here'` is kept.
#
# It also reads a name glued to an encoded line break or tab (`\napi_key=…`
# in a JSON-encoded string) or to an ANSI colour code: the letters the
# encoding leaves in front of the name do not hide it (`_encoded_name`).
# Its second part reads the curl commands the first stage does not
# (`_late_curl_edits`).
#
# Every value it reads is bounded (4096 units), a value that fails has read
# fewer than 12 units, and a value it replaces is consumed with it, so the
# scan stays linear.
def _quote_end(other: str) -> str:
    return r"(?=[\s,;:.!?)\]}>|&<\\`" + other + r"]|$|" + re.escape(MARKER) + ")"


_SQ_UNIT = r"(?:[^'\n]|'')"
_SQ_WORD_UNIT = r"(?:[^'\n]|''|(?<=[A-Za-z0-9])'(?=[A-Za-z]))"
_DQ_UNIT = r'(?:[^"\\\n]|\\[^\n])'
_OPENS_A_VALUE = r"(?![\s,;)\]}])"
_STRICT_QUOTED_VALUE = re.compile(
    r"'(?:(?P<single>" + _SQ_UNIT + r"{6,4096}+)'" + _quote_end('"')
    + r"|(?P<contracted>" + _SQ_WORD_UNIT + r"{12,4096}+)'" + _quote_end('"')
    + r"|(?P<unclosed>(?:" + _SQ_UNIT + r"{6,4096}+|" + _OPENS_A_VALUE + _SQ_WORD_UNIT
    + r"{12,4096}+)[^\n]*))"
    + r'|"(?:(?P<double>' + _DQ_UNIT + r'{6,4096}+)"' + _quote_end("'")
    + r"|(?P<double_unclosed>" + _DQ_UNIT + r"{6,4096}+[^\n]*))")
# The letters an encoded line break, tab or form feed (`\n`, `\u000a`,
# `\x0c`) or an ANSI colour code (`[32m`) leaves at the start of a name.
_ENCODED_NAME_PREFIX = re.compile(
    r"(?:[nrtfv]|u00(?:0[9a-dA-D]|20)|x(?:0[9a-dA-D]|20))(?=[A-Za-z0-9_.-])")
_ANSI_NAME_PREFIX = re.compile(r"[0-9]{0,8}m(?=[A-Za-z0-9_.-])")
_ANSI_BEFORE_NAME = re.compile(r"(?:\x1b|\\(?:u001[bB]|x1[bB]|033|e))\[[0-9;]{0,32}$")


# The last character of an encoding that can be glued to a name: the `\` of
# `\n`, or the `[` or `;` of an ANSI code.
_ENCODED_NAME_AFTER = frozenset("\\[;")


def _encoded_name(value: str, head: re.Match[str]) -> bool:
    """Whether a name that is not a credential is one once the letters an
    encoded break or an ANSI code left at its start are taken off it."""
    return _encoded_credential_name(value, head.start(), head.end("name"))


def _encoded_credential_name(value: str, start: int, end: int) -> bool:
    """`_encoded_name` for the name at `start` to `end`."""
    before = value[start - 1:start]
    if before == "\\":
        prefix = _ENCODED_NAME_PREFIX.match(value, start, end)
    elif before in ("[", ";") and _ANSI_BEFORE_NAME.search(
            value, max(0, start - _ENCODED_BREAK_WINDOW), start) is not None:
        prefix = _ANSI_NAME_PREFIX.match(value, start, end)
    else:
        return False
    return prefix is not None and _is_credential_name(value[prefix.end():end])


def _strict_marker(match: re.Match[str]) -> str:
    """The marker in place of a value `_STRICT_QUOTED_VALUE` read, keeping its
    opening quote, and its closing one when it has a clear end."""
    quote = match[0][0]
    if match.lastgroup in ("unclosed", "double_unclosed"):
        return quote + MARKER + ("\r" if match[0].endswith("\r") else "")
    return quote + MARKER + quote


_QUOTES_AT = frozenset(_QUOTES)
# Some of the characters after a closing quote that `_quote_end` accepts.
_CLEAR_QUOTE_END = frozenset(" \t\r\n\f\v,;:.!?)]}>|&<\\`") | {""}
_QUOTED_MARKER = f'"{MARKER}"'


def _read_the_same_strictly(value: str, start: int, quoted: re.Match[str] | None) -> bool:
    """Whether `_redact_strict_quotes` reads the value the second stage read
    at `start` (`quoted`) the same way, so it can leave it: a closed
    single-quoted value, or a double-quoted marker, followed by a character
    `_quote_end` accepts."""
    if quoted is not None and quoted["single"] is not None:
        after = value[quoted.end():quoted.end() + 1]
        return after in _CLEAR_QUOTE_END or after == '"'
    if value.startswith(_QUOTED_MARKER, start):
        after = value[start + len(_QUOTED_MARKER):start + len(_QUOTED_MARKER) + 1]
        return after in _CLEAR_QUOTE_END or after == "'"
    return False


def _strict_heads(value: str, starts: list[int] | None) -> Any:
    """The names `_redact_strict_quotes` reads, in order: at `starts`, the
    positions the second stage found them at, or else found by a scan."""
    if starts is not None:
        for start in starts:
            if (head := _ASSIGNMENT_HEAD.match(value, start)) is not None:
                yield head
        return
    for head in _credential_heads(value):
        if _is_credential_name(head["name"]) or _encoded_name(value, head):
            yield head


def _strict_quoted_edit(value: str, start: int) -> tuple[str | None, int] | None:
    """The strict reading (`_STRICT_QUOTED_VALUE`) of the quoted value at
    `start`: its replacement and where it ends, or None when there is no such
    value. The replacement is None when the value is to be left as it is: a
    `Basic [REDACTED]` an earlier stage wrote, or the marker it would become."""
    if (quoted := _STRICT_QUOTED_VALUE.match(value, start)) is None:
        return None
    if (quoted[0][1:2] in ("b", "B")
            and _REDACTED_BASIC.fullmatch(quoted[0][1:].rstrip("\r'\"")) is not None):
        return None, quoted.end()
    replacement, end = _strict_marker(quoted), quoted.end()
    if value.startswith(replacement, start) and end == start + len(replacement):
        return None, end
    return replacement, end


# `'name': "`, a credential in a dict repr whose value is double-quoted, as
# Python writes a string that holds a `'` (#498). The name is not one
# `_ASSIGNMENT_HEAD` finds, as a quote comes before its separator, so the
# strict reading is applied to it by a scan of its own.
_REPR_HEAD = re.compile(rf"'(?P<name>{_NAME})'\s{{0,16}}:\s{{0,16}}(?=\")")


def _redact_strict_repr_values(value: str) -> str:
    return _apply_edits(value, _strict_repr_value_edits(value))


def _strict_repr_value_edits(value: str) -> list[_Edit]:
    """The strict reading of every credential's double-quoted value in a dict
    repr (`_REPR_HEAD`), so `{'password': "abc\\"defghij"}` loses its whole
    value. Each name is tried once, and a value that is read is consumed with
    it, so the scan stays linear."""
    edits: list[_Edit] = []
    search_from = 0
    while (head := _REPR_HEAD.search(value, search_from)) is not None:
        search_from = head.end()
        if not _is_credential_name(head["name"]):
            continue
        if (strict := _strict_quoted_edit(value, head.end())) is None:
            continue
        replacement, end = strict
        search_from = end
        if replacement is None:
            continue
        edits.append((head.end(), end, replacement))
    return edits


def _redact_strict_quotes(value: str, starts: list[int] | None = None) -> str:
    return _apply_edits(value, _strict_quote_edits(value, starts))


def _strict_quote_edits(value: str, starts: list[int] | None = None) -> list[_Edit]:
    """The third stage's reading of credential values, over the second
    stage's output. `starts` are where the second stage found the names
    (`_redact_doubled_quote_hidden_assignments`); without them they are
    found again.

    Each name is tried once, and a credential's value that is replaced is
    consumed with it: a name inside it is skipped. A bare value is read only
    after a name glued to an encoded break: the second stage read the bare
    value after every other credential name the same way already.
    """
    edits: list[_Edit] = []
    search_from = 0
    for head in _strict_heads(value, starts):
        if head.start() < search_from:
            continue
        search_from = head.end()
        if value[head.end():head.end() + 1] in _QUOTES_AT:
            if (strict := _strict_quoted_edit(value, head.end())) is None:
                continue
            replacement, end = strict
            if replacement is None:
                search_from = end
                continue
        elif not _is_credential_name(head["name"]) and (bare_end := _value_end(
                value, head.end(), value[max(0, head.start() - 3):head.start()])) is not None:
            replacement, end = MARKER, bare_end
        else:
            continue
        edits.append((head.end(), end, replacement))
        search_from = end
    return edits


# Every credential name (`is_credential_key`) holds one of
# `_CREDENTIAL_NAME_PARTS`. A nested value, every reading of the second stage
# and every rule of the first stage that reads a name start at a credential
# name followed by `:` or `=`, so text without both cannot match them, and
# skips them. Most text an agent records is like that.
def _may_hold_credential_assignment(value: str, lowered: str | None = None) -> bool:
    if ":" not in value and "=" not in value:
        return False
    if lowered is None:
        lowered = value.lower()
    for part in _CREDENTIAL_NAME_PARTS:
        if part in lowered:
            return True
    return False


# For each rule of `_FIRST_STAGE`, something every text it changes holds,
# checked on the text and on it in lower case (#500). A text without it
# skips the rule, which would leave it as it is. The letters these look for
# in lower case are ones only their ASCII capitals match without regard to
# case. (`i` is not: `İ` and `ı` match it too, so `authorization` is looked
# for as `author` and `zat`.)
_GH_TOKEN_PREFIX = re.compile(r"gh[pousr]_")
_FIRST_STAGE_GATES = (
    lambda value, lowered: "bearer" in lowered,
    lambda value, lowered: "sk-" in value,
    lambda value, lowered: "AKIA" in value or "ASIA" in value,
    lambda value, lowered: _GH_TOKEN_PREFIX.search(value) is not None,
    lambda value, lowered: "xox" in value,
    lambda value, lowered: "eyJ" in value,
    lambda value, lowered: "PRIVATE KEY-----" in value,
    lambda value, lowered: "author" in lowered and "zat" in lowered,
    lambda value, lowered: "curl" in lowered,
    # The rules that read a name change a text only at a credential name
    # with `:` or `=` after it.
    _may_hold_credential_assignment,
    _may_hold_credential_assignment,
    lambda value, lowered: (("|" in value or ">" in value)
                            and _may_hold_credential_assignment(value, lowered)),
    _may_hold_credential_assignment,
    _may_hold_credential_assignment,
    _may_hold_credential_assignment,
    lambda value, lowered: "://" in value,
    _may_hold_credential_assignment,
)


# What a `curl` word `_late_curl_edits` reads may be glued to: a letter,
# digit, `_` or `-` before it (the end of an encoded blank or ANSI code), or a
# quote around it (an argv list item).
_LATE_CURL_BEFORE = frozenset("_-\"'")
_LATE_CURL_AFTER = frozenset("\"'\r\n") | {""}
_BLANKS_TO_LINE_END = re.compile(r"[ \t]*(?:\r?\n|$)")


def _may_hold_late_curl(value: str) -> bool:
    """Whether a `curl` word in `value` is one `_late_curl_edits` reads: glued
    to what comes before it, or quoted or alone at the end of its line, as an
    argv list item is. Each `curl` word is checked in a bounded number of
    steps."""
    if not ("rl" in value or "RL" in value or "rL" in value or "Rl" in value):
        return False
    for curl in _ANY_CURL.finditer(value):
        start, end = curl.start(), curl.end()
        before, after = value[start - 1:start], value[end:end + 1]
        if (before.isalnum() or before in _LATE_CURL_BEFORE and before
                or after in _LATE_CURL_AFTER
                or after in (" ", "\t") and _BLANKS_TO_LINE_END.match(value, end) is not None):
            return True
    return False


# A `curl` item with a `,` after it, as `_FLOW_ARGV_AFTER` reads it, and the
# ends of it, with a `,` or a blank, in any letter case, which a substring search finds faster than
# the regex.
_FLOW_CURL = re.compile(r"(?<![\w-])curl'?[ \t]{0,64},", re.IGNORECASE)
_FLOW_CURL_TAILS = tuple(f"{r}{l}{quote}{after}" for r in "rR" for l in "lL"
                         for quote in ("", "'") for after in ", \t")


def _may_hold_flow_list(value: str) -> bool:
    """Whether `value` may hold a curl command written as a flow list: a `[`,
    and a `curl` item with a `,` after it, perhaps after blanks."""
    return ("[" in value and any(tail in value for tail in _FLOW_CURL_TAILS)
            and _FLOW_CURL.search(value) is not None)


# A credential written as a Python string literal with a prefix (#524), as
# Python prints bytes headers and settings objects: `{'token': b'…'}`,
# `{b'password': rb'…'}`, `password=b'…'`, `{"api_key": u"…"}`. The prefix
# (`b`, `r`, `u`, `f`, `rb`, `br`, `fr`, `rf`, in any letter case) is part of
# the quoting. A `:` or `=`, at most 16 blanks and a prefix with a quote after
# it is where such a value starts (`_PREFIXED_LITERAL`); the name is read
# backwards from the separator (`_prefixed_literal_name`).
_PREFIXED_LITERAL = re.compile(r"[:=]\s{0,16}" + _STRING_PREFIX + r"(?=['\"])")
# `Authorization: b'Basic …'`, the `Basic` rule (`_BASIC_AUTHORIZATION`) with
# a prefix before the value's quote. The scheme is kept.
_PREFIXED_BASIC_AUTHORIZATION = re.compile(
    r"(?i)(?P<prefix>\bauthorization[\"']?\]?\s{0,16}[:=]\s{0,16}"
    r"(?:[bf]r?|r[bf]?|u)[\"']basic[ \t]{1,16})"
    r"[A-Za-z0-9+/]{4,4096}={0,2}")


def _prefixed_literal_name(value: str, separator: int) -> str | None:
    """The name before the separator at `separator`, or None when there is
    none (`_prefixed_literal_span`)."""
    if (span := _prefixed_literal_span(value, separator)) is None:
        return None
    return value[span[0]:span[1]]


def _prefixed_literal_span(value: str, separator: int) -> tuple[int, int, bool] | None:
    """Where the name before the separator at `separator` starts and ends,
    and whether it is quoted, or None when there is no name: a name in
    quotes before a `:`, as a dict repr or JSON writes it (the bytes key
    `b'password'` included), or a bare name before a `:` or `=`. At most 16
    blanks may come between. A name is 1 to 128 name characters, and a bare
    one the whole run of them, as `_ASSIGNMENT_HEAD` reads it. Each call
    reads at most 146 characters."""
    end = separator
    while end > 0 and separator - end < 16 and value[end - 1].isspace():
        end -= 1
    if end > 0 and value[end - 1].isspace():
        return None
    quote = value[end - 1:end]
    quoted = quote in _QUOTES_AT
    if quoted:
        if value[separator] != ":":
            return None
        end -= 1
    start = end
    while start > 0 and end - start <= 128 and value[start - 1] in _NAME_CHARS:
        start -= 1
    if start == end or end - start > 128:
        return None
    if quoted and value[start - 1:start] != quote:
        return None
    return start, end, quoted


def _redact_prefixed_literals(value: str, steps: list[list[_Edit]] | None = None) -> str:
    """The reading of prefixed string literals (#524), for the last part of
    the third stage. A `Basic` credential after an Authorization name loses
    its base64 and keeps its scheme. Then each credential's prefixed value is
    read as the strict reading reads a quoted value (`_strict_quoted_edit`),
    and the prefix and quotes are kept.

    Each separator is tried once, its name is read in a bounded number of
    steps, and a value that is read is consumed with it, so the scan stays
    linear.
    """
    lowered = value.lower()
    if "author" in lowered and "zat" in lowered:
        value = _edited(value, _sub_edits(
            _PREFIXED_BASIC_AUTHORIZATION, lambda match: f"{match['prefix']}{MARKER}", value), steps)
    edits: list[_Edit] = []
    search_from = 0
    for head in _PREFIXED_LITERAL.finditer(value):
        if head.start() < search_from:
            continue
        if (span := _prefixed_literal_span(value, head.start())) is None:
            continue
        name_start, name_end, quoted = span
        if not (_is_credential_name(value[name_start:name_end])
                or (not quoted and _encoded_credential_name(value, name_start, name_end))):
            continue
        if (strict := _strict_quoted_edit(value, head.end())) is None:
            continue
        replacement, end = strict
        search_from = end
        if replacement is None:
            continue
        edits.append((head.end(), end, replacement))
    return _edited(value, edits, steps)


def _third_stage(value: str, may_match: bool, heads: list[int] | None = None,
                 steps: list[list[_Edit]] | None = None) -> str:
    """The third stage of `_redact_values` (#496), over the second stage's
    output: the strict reading of credential values (`_redact_strict_quotes`),
    at the names the second stage found (`heads`) when it ran, then the curl
    commands the first stage does not read (`_late_curl_edits`), then those
    written as a YAML flow list (`_flow_list_edits`, #498), then the strict
    reading of dict-repr values (`_redact_strict_repr_values`, #498), then
    prefixed string literals (`_redact_prefixed_literals`, #524), then
    JSON-escaped pairs with a prefixed value (`_escaped_prefixed_edits`,
    #524), then URL passwords read to the last `@` before the host
    (`_URL_PASSWORD_TO_THE_LAST_AT`, #540), then URL passwords holding a `/`
    (`_URL_PASSWORD_HOLDING_A_SLASH`, #558). Each only replaces more text.
    The two #498 parts run after the parts before them, and the #524, #540
    and #558 parts last, so each part reads what it read before, and no
    #524, #540 or #558 marker hides text from another rule.

    A curl password needs a `curl` word and a `:`, and a flow list a `[` and
    a `curl` item with a `,` after it. The strict reading can only find what
    the second stage did not in a quoted value, which needs a quote, or
    after a name glued to an encoded break or ANSI code, which needs a
    backslash or ESC; without them it reads values as
    `_redact_doubled_quote_hidden_assignments` does. A dict-repr value needs
    a `'` around its name and a `"` before its value, and a prefixed
    literal a quote, with a `:` or `=` before its prefix
    (`_PREFIXED_LITERAL`), an escaped pair a `\\"`, and a URL password `://`
    and `@`. Text without them skips each part.
    """
    if (may_match and (heads is None or heads)
            and ("'" in value or '"' in value or "\\" in value or "\x1b" in value)):
        value = _edited(value, _strict_quote_edits(value, heads), steps)
    if ":" in value and _may_hold_late_curl(value):
        value = _edited(value, _late_curl_edits(value), steps)
    if ":" in value and _may_hold_flow_list(value):
        value = _edited(value, _flow_list_edits(value), steps)
    if may_match and "'" in value and '"' in value:
        value = _edited(value, _strict_repr_value_edits(value), steps)
    if (may_match and ("'" in value or '"' in value)
            and _PREFIXED_LITERAL.search(value) is not None):
        value = _redact_prefixed_literals(value, steps)
    if may_match and '\\"' in value:
        value = _edited(value, _escaped_prefixed_edits(value), steps)
    if "://" in value and "@" in value:
        for pattern in (_URL_PASSWORD_TO_THE_LAST_AT, _URL_PASSWORD_HOLDING_A_SLASH):
            value = _edited(value, _sub_edits(
                pattern, lambda match: f"{match['prefix']}{MARKER}@", value), steps)
    return value


def _redact_values(value: str) -> str:
    """Replace every credential the policy finds in a string (`_redact`)."""
    return _redact(value, None)


def _redacted_spans(value: str) -> list[tuple[int, int]]:
    """The slices of `value` that `_redact_values` replaces, as (start, end)
    pairs in order, apart and not touching. Every character outside them is
    in its output, in order, and every one inside them was replaced. A caller
    that replaces these slices and more of `value` keeps nothing the policy
    removes, whatever its own rules cut."""
    steps: list[list[_Edit]] = []
    _redact(value, steps)
    origins = list(range(len(value)))
    for edits in steps:
        moved: list[int] = []
        position = 0
        for start, end, replacement in edits:
            moved += origins[position:start]
            moved += [-1] * len(replacement)
            position = end
        moved += origins[position:]
        origins = moved
    spans: list[tuple[int, int]] = []
    kept_to = 0
    for origin in origins:
        if origin > kept_to:
            spans.append((kept_to, origin))
        if origin >= 0:
            kept_to = origin + 1
    if kept_to < len(value):
        spans.append((kept_to, len(value)))
    return spans


def _edited(value: str, edits: list[_Edit], steps: list[list[_Edit]] | None) -> str:
    """`value` with `edits` applied, noted in `steps` when it is given."""
    if steps is not None and edits:
        steps.append([_kept_ends(value, edit) for edit in edits])
    return _apply_edits(value, edits)


def _kept_ends(value: str, edit: _Edit) -> _Edit:
    """`edit` without the text its slice and its replacement begin and end
    with (the name, separator and quotes a rule keeps), but never without
    part of the marker: text the marker takes the place of is not kept
    because it reads the same (`DB_PASSWORD:ACTED]` becomes
    `DB_PASSWORD:[REDACTED]`). An edit that writes no marker is kept whole,
    and one that writes what was there already is no edit."""
    start, end, replacement = edit
    text = value[start:end]
    marker = replacement.find(MARKER)
    if text == replacement:
        return start, start, ""
    if marker < 0:
        return edit
    prefix = 0
    while prefix < min(marker, len(text)) and text[prefix] == replacement[prefix]:
        prefix += 1
    after = len(replacement) - marker - len(MARKER)
    suffix = 0
    while suffix < min(after, len(text) - prefix) and text[-1 - suffix] == replacement[-1 - suffix]:
        suffix += 1
    return start + prefix, end - suffix, replacement[prefix:len(replacement) - suffix]


def _redact(value: str, steps: list[list[_Edit]] | None) -> str:
    """Replace every credential the policy finds in a string. Each edit is
    noted in `steps` when it is given (`_redacted_spans`).

    Stage 0 finds the quoted values nested in a credential's value in the
    input (`_nested_value_spans`) and replaces nothing. Stage 1
    (`_FIRST_STAGE`) is every rule as it ran before #484, each over the
    previous one's output, so the result keeps every redaction they made. The
    nested values are followed through each of those rules (`_map_spans`) and
    then replaced in stage 1's output, so what those rules rewrite inside a
    nested value, or later on its line, cannot keep it, and replacing it
    cannot hide anything those rules read inside it. Stage 2
    (`_redact_doubled_quotes`) then reads single-quoted values with `''` as an
    escape, and only replaces more text. Stage 3 (`_third_stage`, #496)
    reads credential values more strictly, names glued to an encoded break,
    curl commands glued to one or written as an argv list, and (#498) curl
    commands written as a YAML flow list and dict-repr values, and (#524)
    credentials written as prefixed string literals (`b'…'`), and (#540)
    URL passwords holding `@` or blanks, and (#558) URL passwords holding
    `/`, and only replaces more text too.

    Each rule of stage 1 is skipped on text that lacks what every text it
    changes holds (`_FIRST_STAGE_GATES`, #500), and the scans for credential
    names read only names that hold a credential name part
    (`_credential_heads`). Stages 0 and 2 are skipped where they cannot match
    (`_may_hold_credential_assignment`). Without a `'`, stage 2 reads a
    credential's value as the last rule of stage 1 does, or not at all
    (`_redact_doubled_quote_hidden_assignments`), so when that rule made no
    edit and stage 0 found nothing, stage 2 has nothing to do either. With no
    nested value to follow, stage 1 needs no edits: its rules run as text
    functions (`_FIRST_STAGE_TEXT`), and only the last reports its edits.
    The last scan of stage 1, or of stage 2 when it runs, also notes where
    stage 3 may read a value differently (`heads`), and stage 3 reads only
    there.
    """
    original = value
    may_match = _may_hold_credential_assignment(value)
    spans = (_nested_value_spans(value) if may_match and ("'" in value or '"' in value)
             else [])
    second_stage = True
    heads: list[int] | None = None
    lowered = value.lower()
    if spans:
        for gate, rule in zip(_FIRST_STAGE_GATES, _FIRST_STAGE):
            if not gate(value, lowered):
                continue
            edits = rule(value)
            if edits:
                spans = _map_spans(spans, _narrowed(value, edits))
                value = _edited(value, edits, steps)
                lowered = value.lower()
        value = _edited(value, _replace_span_edits(value, spans), steps)
    else:
        for gate, rule, text_rule in zip(_FIRST_STAGE_GATES, _FIRST_STAGE, _FIRST_STAGE_TEXT):
            if gate(value, lowered):
                changed = text_rule(value) if steps is None else _edited(value, rule(value), steps)
                if changed != value:
                    value, lowered = changed, changed.lower()
        heads = [] if may_match else None
        edits = (_hidden_assignment_edits(value, heads)
                 if _FIRST_STAGE_GATES[-1](value, lowered) else [])
        second_stage = bool(edits) or "'" in value
        if edits:
            heads = None
            value = _edited(value, edits, steps)
    if value != original:
        may_match = _may_hold_credential_assignment(value)
    if may_match and second_stage:
        heads = []
        value = _redact_doubled_quotes(value, heads, steps)
    return _third_stage(value, may_match, heads, steps)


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
