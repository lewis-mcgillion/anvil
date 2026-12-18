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


def is_credential_key(key: str) -> bool:
    """Whether a payload key names a credential."""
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
_URL_PASSWORD = re.compile(
    r"(?<![A-Za-z0-9+.-])(?P<prefix>[A-Za-z][A-Za-z0-9+.-]{0,31}://[^/\s:@]{0,256}:)"
    r"(?P<password>[^/\s@]{1,256})@")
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
# A short-flag word whose last flag is `u`. Only curl's flags that take no
# argument may come before it: in `-ou`, `u` is `-o`'s file name. A flag
# starts wherever no word character or dash comes right before it, so a
# quote, bracket, comma or markup does not hide it: `["curl", "-u", ...]`,
# `'-u admin:pw'`, `(-u admin:pw)` and `curl "-u" admin:pw` all count.
_CURL_USER_FLAG = re.compile(
    _WORD_START + r"(?:-[#:0-6aBfgGIijJklLMnNOpqRsSvVZ]*u|--user(?=[=\s\\\"']|$))")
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
# (`- name: |`) that column is after the dash, not before it. The header is
# matched here and the lines are walked in `_redact_yaml_blocks`, without a
# regex.
_YAML_BLOCK_HEADER = re.compile(
    rf"(?m)^(?P<indent>[ \t]{{0,64}}(?:-[ \t]{{1,16}})?)(?P<name>{_NAME})[ \t]{{0,16}}:[ \t]{{0,16}}"
    r"[|>][1-9+-]{0,2}[ \t]{0,64}(?:#[^\r\n]{0,1024})?\r?$\n?")


def _redact_named(match: re.Match[str]) -> str:
    if not is_credential_key(match["name"]):
        return match[0]
    quote = '"' if match[0].startswith('"') else ""
    value = f'"{MARKER}"' if quote else MARKER
    return f'{quote}{match["name"]}{quote}{match["sep"]}{value}'


def _redact_repr_value(match: re.Match[str]) -> str:
    quote = '"' if match["double"] is not None else "'"
    held = match["double"] if quote == '"' else match["single"]
    if not is_credential_key(match["name"]) or _REDACTED_BASIC.fullmatch(held):
        return match[0]
    return f"'{match['name']}'{match['sep']}{quote}{MARKER}{quote}"


def _redact_escaped_value(match: re.Match[str]) -> str:
    if not is_credential_key(match["name"]):
        return match[0]
    return f'\\"{match["name"]}\\"{match["sep"]}\\"{MARKER}\\"'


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


def _redact_curl_users(value: str) -> str:
    """Replace the password in every curl `-u user:password` argument.

    Each line from a `curl` word to its end is searched once for user flags,
    each flag's argument is read once by `_shell_word`, and the search for the
    next `curl` resumes at the end of the line, so the scan stays linear.
    """
    parts: list[str] = []
    position = search_from = 0
    while (curl := _CURL.search(value, search_from)) is not None:
        line_end = _line_end(value, curl.end())
        index = curl.end()
        while (flag := _CURL_USER_FLAG.search(value, index, line_end)) is not None:
            if value[flag.end():flag.end() + 1] == "=":
                value_start = flag.end() + 1
            else:
                value_start = _skip_blanks(value, flag.end(), line_end)
            word_end, colon, colon_quote, cut = _shell_word(value, value_start, line_end)
            index = max(word_end, flag.end())
            if colon < 0 or not value[colon + 1:word_end].strip(_QUOTES):
                continue
            parts.append(value[position:colon + 1])
            parts.append(MARKER if cut else
                         _password_replacement(value[colon + 1:word_end], colon_quote))
            position = word_end
        search_from = line_end
    if not parts:
        return value
    parts.append(value[position:])
    return "".join(parts)


def _redact_quoted_value(match: re.Match[str]) -> str:
    if not is_credential_key(match["name"]):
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


def _redact_hidden_assignments(value: str) -> str:
    """Replace the value after every credential name, including names that
    sit inside an innocent assignment's value.

    Each name start is tried once: an innocent name resumes the scan after its
    separator, and a credential resumes it after the value it replaced, so a
    name inside that value goes with it. A name, a separator and a value are
    each bounded and a value is read at most twice, so every position costs a
    bounded number of steps and the scan stays linear.
    """
    parts: list[str] = []
    position = search_from = 0
    while (head := _ASSIGNMENT_HEAD.search(value, search_from)) is not None:
        search_from = head.end()
        if not is_credential_key(head["name"]):
            continue
        if (quoted := _QUOTED_VALUE.match(value, head.end())) is not None:
            quote = '"' if quoted["double"] is not None else "'"
            replacement, end = f"{quote}{MARKER}{quote}", quoted.end()
        elif (bare_end := _value_end(value, head.end(),
                                     value[max(0, head.start() - 3):head.start()])) is not None:
            replacement, end = MARKER, bare_end
        else:
            continue
        parts.append(value[position:head.end()])
        parts.append(replacement)
        position = search_from = end
    if not parts:
        return value
    parts.append(value[position:])
    return "".join(parts)


def _redact_yaml_blocks(value: str) -> str:
    """Replace the lines of a credential-named YAML block scalar.

    The block is every following line that is blank or indented past the
    column where the name starts, which for a list item is after the dash.
    Trailing blank lines stay outside it. The 6-character floor counts the
    value's characters: each line without its indentation, trailing spaces or
    line break. Each scan resumes after the lines it walked, and an innocent
    header walks none, so every line is read a bounded number of times.
    """
    parts: list[str] = []
    position = search_from = 0
    while (header := _YAML_BLOCK_HEADER.search(value, search_from)) is not None:
        search_from = header.end()
        if not header[0].endswith("\n") or not is_credential_key(header["name"]):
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
        parts.append(value[position:header.end()])
        parts.append(f"{content_indent}{MARKER}{ending}")
        position = end
    if not parts:
        return value
    parts.append(value[position:])
    return "".join(parts)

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


def _redact_values_as_before(value: str) -> str:
    """The first stage of `_redact_values`: every rule as it ran before #484.

    It stays as it was, rule for rule and in the same order, so its output
    holds every redaction the policy made before. The one change since is
    that the curl rule skips an encoded blank after any run of backslashes
    (`_ENCODED_BLANK`). The rules that widened the policy in #484 run after
    it, in `_redact_doubled_quotes_and_nested_values`.
    """
    # Private keys are removed after the token patterns and before the named
    # credentials, the order the single-regex version applied them in.
    for pattern in CREDENTIAL_VALUES:
        value = pattern.sub(MARKER, value)
    value = _redact_private_keys(value)
    value = _BASIC_AUTHORIZATION.sub(lambda match: f"{match['prefix']}{MARKER}", value)
    value = _redact_curl_users(value)
    value = _REPR_ASSIGNMENT.sub(_redact_repr_value, value)
    value = _ESCAPED_QUOTED_ASSIGNMENT.sub(_redact_escaped_value, value)
    value = _redact_yaml_blocks(value)
    value = _QUOTED_ASSIGNMENT.sub(_redact_named, value)
    value = _QUOTED_VALUE_ASSIGNMENT.sub(_redact_quoted_value, value)
    value = _BARE_ASSIGNMENT.sub(_redact_named, value)
    value = _URL_PASSWORD.sub(lambda match: f"{match['prefix']}{MARKER}@", value)
    return _redact_hidden_assignments(value)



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
# the quote and leaves the quoted secret after it. The nested head is the bare
# characters up to a separator that a quote follows, after at most 16 spaces
# or tabs, and its value is read by `_nested_value_end`.
_NESTED_QUOTED_HEAD = re.compile(r"[^\s,;\"']{0,4096}[:=][ \t]{0,16}(?=[\"'])")
_NESTED_QUOTED_VALUE = re.compile(r"'(?:[^'\n]|''){0,4096}+'(?!')|\"[^\"\n]{0,4096}\"")
_BARE_RUN = re.compile(r"[^\s,;\"']*")
_BLANKS = re.compile(r"[ \t]{0,16}")
# The first stage replaces a nested head that is 6 or more characters long
# (`token=` in `a='api_key: token='…'`) but not the quoted value after it, so
# its output has the marker straight before that value:
# `a='api_key: [REDACTED]'…'`. The same output comes from text that holds no
# nested assignment, `x='token=abcdefgh' y` giving `x='token=[REDACTED]' y`,
# where the quote after the marker closes the outer value. Only the input
# tells them apart, so the nested values are first collected from the input
# (`_nested_quoted_values`) and a quoted value after a marker is replaced only
# when the input has it as a nested value (`_redact_nested_after_marker`).
_MARKER_BEFORE_QUOTE = re.compile(re.escape(MARKER) + r"[ \t]{0,16}(?=[\"'])")
# Nested values are compared on their length and first 4096 characters, so
# a comparison costs a bounded number of steps.
_NESTED_KEY_LIMIT = 4096
# The second stage reads each name again, so it remembers recent answers.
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


def _nested_key(value: str, start: int, end: int) -> tuple[int, str]:
    return end - start, value[start:min(end, start + _NESTED_KEY_LIMIT)]


def _nested_quoted_values(value: str) -> set[tuple[int, str]]:
    """The quoted values nested in a credential's value in the input (keys
    from `_nested_key`), as `_redact_nested_after_marker` looks them up.

    Every name and separator is read once. A nested head's bare characters
    form one run, which is read once however many names start in it, and a
    nested value found is consumed, so the scan stays linear.
    """
    found: set[tuple[int, str]] = set()
    line_end = _LineEnds(value)
    run_end = -1
    search_from = 0
    while (head := _ASSIGNMENT_HEAD.search(value, search_from)) is not None:
        search_from = head.end()
        if not _is_credential_name(head["name"]):
            continue
        if head.end() >= run_end:
            run_end = _BARE_RUN.match(value, head.end()).end()
        # A nested head is at most 4096 bare characters and its separator,
        # which ends the run, so a quote follows after its blanks.
        if not (head.end() < run_end <= head.end() + 4097 and value[run_end - 1] in ":="):
            continue
        quote = _BLANKS.match(value, run_end).end()
        if value[quote:quote + 1] not in ("'", '"'):
            continue
        end = _nested_value_end(value, quote, line_end)
        found.add(_nested_key(value, quote, end))
        search_from = max(search_from, end)
    return found


def _redact_nested_after_marker(value: str, nested: set[tuple[int, str]]) -> str:
    """Replace a quoted value that follows a marker when the input had it as
    a nested value (`_MARKER_BEFORE_QUOTE`): `a='api_key: [REDACTED]'…'`
    becomes `a='api_key: [REDACTED]`."""
    if not nested:
        return value
    lengths = {length for length, _ in nested}
    line_end = _LineEnds(value)
    parts: list[str] = []
    position = search_from = 0
    while (marker := _MARKER_BEFORE_QUOTE.search(value, search_from)) is not None:
        search_from = marker.end()
        end = _nested_value_end(value, marker.end(), line_end)
        if end - marker.end() not in lengths or _nested_key(value, marker.end(), end) not in nested:
            continue
        parts.append(value[position:marker.start()])
        parts.append(MARKER)
        position = search_from = end
    if not parts:
        return value
    parts.append(value[position:])
    return "".join(parts)


def _redact_doubled_quote_hidden_assignments(value: str) -> str:
    """`_redact_hidden_assignments` with the second stage's readings: a
    single-quoted value read with `''` as an escape (`_SINGLE_QUOTED`), and a
    nested assignment's quoted value replaced with the credential's value.

    Each name start is tried once: an innocent name resumes the scan after its
    separator, and a credential resumes it after the value it replaced. A
    name, a separator and a value are each bounded, and a value is read a
    bounded number of times: once as a quoted value, once as a nested
    assignment's head and once as a bare value. A value that runs to the end
    of its line is consumed with it. So the scan stays linear.
    """
    line_end = _LineEnds(value)
    parts: list[str] = []
    position = search_from = 0
    while (head := _ASSIGNMENT_HEAD.search(value, search_from)) is not None:
        search_from = head.end()
        if not _is_credential_name(head["name"]):
            continue
        if (quoted := _DOUBLED_QUOTE_VALUE.match(value, head.end())) is not None:
            replacement, end = _quoted_marker(quoted), quoted.end()
        elif (nested := _NESTED_QUOTED_HEAD.match(value, head.end())) is not None:
            replacement, end = MARKER, _nested_value_end(value, nested.end(), line_end)
            if end - head.end() < 6:
                continue
        elif (bare_end := _value_end(value, head.end(),
                                     value[max(0, head.start() - 3):head.start()])) is not None:
            replacement, end = MARKER, bare_end
        else:
            continue
        parts.append(value[position:head.end()])
        parts.append(replacement)
        position = search_from = end
    if not parts:
        return value
    parts.append(value[position:])
    return "".join(parts)


def _redact_doubled_quotes_and_nested_values(value: str, nested: set[tuple[int, str]]) -> str:
    """The second stage of `_redact_values`, over the first stage's output."""
    value = _DOUBLED_QUOTE_REPR_ASSIGNMENT.sub(_redact_doubled_quote_repr_value, value)
    value = _DOUBLED_QUOTE_ASSIGNMENT.sub(_redact_doubled_quote_value, value)
    value = _redact_nested_after_marker(value, nested)
    return _redact_doubled_quote_hidden_assignments(value)


def _redact_values(value: str) -> str:
    """Replace every credential the policy finds in a string, in two stages.

    The first stage is the policy as it was before #484
    (`_redact_values_as_before`), so the result keeps every redaction it made.
    The second reads single-quoted values with `''` as an escape and replaces
    quoted values nested in a credential's value, over the first stage's
    output, and only replaces more text.
    """
    nested = _nested_quoted_values(value)
    return _redact_doubled_quotes_and_nested_values(_redact_values_as_before(value), nested)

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
