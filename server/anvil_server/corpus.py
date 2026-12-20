"""Review and approve recorded sessions before they enter a corpus (#467).

A corpus in this repository must hold no employer data and no real secrets, so
a sealed run reaches it in two steps:

``anvil corpus review`` renders the run as a plain-text review file: every
field the export would hold, one line (or one gutter-prefixed block) per JSON leaf, with
redactions, secret-scan matches, deny-list matches and unreadable content
marked, and a summary of files touched, hosts, paths and email addresses
mentioned.

``anvil corpus add`` exports nothing unless the user approves with
``--approve RUN_ID:CONTENT_SHA256``. It renders the review again from the run
as it is now and refuses unless the result equals, byte for byte, the review
file the user read. The exported content is then *parsed back out of that
review file*, so add writes exactly what review showed: a field review did not
show cannot be exported, because it is not in the review to parse. The parsed
content must also hash to the approved hash, which is the run's current hash.

The secret scan is the repository's own: the ``pattern`` that
``scripts/verify.sh`` greps for, read from that script, so the two cannot
drift apart.

Nothing here executes a recorded tool, contacts a model provider or writes
outside the corpus and review folders.
"""

from __future__ import annotations

import errno
import functools
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
import urllib.parse
import warnings
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from uuid import UUID

from .bundles import export_bundle, import_bundle, validate_recording_archive
from .canonical import CanonicalizationError, canonical_hash
from .policy import MARKER

#: Exit code for a refusal: unapproved, changed since review, a secret-scan or
#: deny-list match, an invalid recording, or a corpus that does not verify.
EXIT_REFUSED = 4
ENTRY_VERSION = "1"
ENTRY_FILE = "recording.json"
MANIFEST_FILE = "manifest.json"
DENY_FILE = ".anvil-corpus-deny"
#: The review file's suffix. It is plain text, never Markdown: a Markdown
#: preview hides inline HTML such as ``<!-- -->`` or ``<details>``, and the
#: reviewer must see every character that would be committed.
REVIEW_SUFFIX = ".review.txt"
SECRET_SCAN = Path("scripts") / "verify.sh"
CONTENT_HEADING = "## Everything that would be committed"
APPROVAL_HEADING = "## Approval"

_PATTERN_LINE = re.compile(r"^pattern='([^']*)'$", re.MULTILINE)
_APPROVAL = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}):([0-9a-f]{64})")
_HASH_LINE = re.compile(r"^- Content SHA-256: `([0-9a-f]{64})`$", re.MULTILINE)
_FLAGS = re.compile(r"((?: \[[a-z-]+\])*) = ")
_TEXT_HEADER = re.compile(r"text \(([1-9][0-9]*) lines\):")
_URL_HOST = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*://(?:[^\s/@\"'<>]*@)?(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9._-]+)")
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)\b")
_PATH = re.compile(r"(?<![\w/:.~-])((?:~|\.{1,2})?/[\w.@+-]+(?:/[\w.@+-]+)+|[A-Za-z]:\\[^\s\"'<>|]+)")
_FILE_KEYS = frozenset({"path", "file_path", "filePath", "notebook_path"})
_UNSET = object()
_HIDDEN = frozenset({"Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp"})
#: Characters outside those categories that render as nothing or as blank:
#: variation selectors, fillers, the combining grapheme joiner, the Khmer
#: inherent vowels, the Mongolian free variation selectors and the blank
#: Braille pattern. Non-ASCII spaces (``Zs``) are escaped as well.
_INVISIBLE = frozenset([0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, *range(0x180B, 0x1810), 0x2800, 0x3164,
                        0xFFA0, *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0)])
#: A value line longer than this is content a reviewer cannot practically read.
OPAQUE_LINE = 500
#: A base64-like run at least this long, mixing upper case, lower case and digits.
_BLOB = re.compile(r"[A-Za-z0-9+/_-]{100,}")
#: A run of at least 64 hexadecimal digits, either case.
_HEX_RUN = re.compile(r"[0-9A-Fa-f]{64,}")
#: Wrapped base64: pieces of at least 40 base64 characters, separated by
#: whitespace (newlines and indentation) or escaped ``\n``, totalling 100.
_WRAP_SPLIT = re.compile(r"(?:\s|\\[nrt])+")
_WRAP_PIECE = re.compile(r"[A-Za-z0-9+/_=-]{40,}")
_WRAP_MIN_PIECE, _WRAP_MIN_TOTAL = 40, 100
#: Three dot-separated base64url segments, as a JWT is written.
_JWT = re.compile(r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]+)\.([A-Za-z0-9_-]+)(?![A-Za-z0-9_.-])")
_JWT_MIN_SEGMENT = 20
#: A recording's own digests: a field named ``sha256`` or ``*_sha256`` holding
#: exactly 64 lower-case hex digits is not flagged as opaque.
_DIGEST = re.compile(r"[0-9a-f]{64}")
_JSON_ESCAPE = re.compile(r'\\(u[0-9a-fA-F]{4}|["\\/bfnrt])')
_ESCAPED = {'"': '"', "\\": "\\", "/": "/", "b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_GLOB_CHARS = frozenset("*?[")
_SHELL_ESCAPE = re.compile(r"\\(.)")
#: Strings this short are cached when decoded; longer ones are decoded each time.
_CACHE_LIMIT = 4096
#: POSIX bracket expressions, which grep -E reads and Python's re does not.
_POSIX_BRACKET = re.compile(r"\[([:.=])[^\]]*\1\]")
#: Multi-line values are shown one line a row behind this gutter, so no
#: recorded line can look like a heading, a fence or the end of the file.
GUTTER = "  | "
#: A run of more than ``_BLANK_RUN`` empty lines is shown as one marker row.
_BLANK_RUN = 3
_BLANK_MARK = re.compile(r"  ~ \[([1-9][0-9]*) blank lines\]")


class CorpusRefused(Exception):
    """The corpus step refused; ``code`` is stable, the message never repeats run content."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# The repository's secret scan and the deny list


def find_repository(start: Path) -> Path | None:
    """The nearest directory at or above ``start`` holding ``scripts/verify.sh``.

    Used only from this package's own folder (:func:`package_repository`):
    the nearest ``verify.sh`` above an arbitrary folder may be another project's.
    """
    path = Path(os.path.abspath(start))
    for candidate in (path, *path.parents):
        if (candidate / SECRET_SCAN).is_file():
            return candidate
    return None


def package_repository() -> Path | None:
    """The repository this package was loaded from, if it holds ``scripts/verify.sh``.

    The secret scan must be this repository's, not whatever ``verify.sh`` is
    nearest to the current folder, so without ``--repo`` the CLI uses only
    this. An installed package has no repository, and the CLI then needs
    ``--repo``.
    """
    here = Path(__file__).resolve()
    root = find_repository(here.parent)
    # Only the checkout holding this very file: server/anvil_server/corpus.py.
    return root if root is not None and root == here.parents[2] else None


def secret_pattern(repository: Path) -> re.Pattern[str]:
    """The credential pattern ``scripts/verify.sh`` scans every tracked file for.

    The pattern is a POSIX extended regular expression that grep reads. A
    pattern Python's ``re`` would read differently (a POSIX bracket expression
    such as ``[[:alnum:]]``, or anything ``re`` warns about) is refused rather
    than compiled into a scan that silently matches something else.
    """
    try:
        script = (Path(repository) / SECRET_SCAN).read_text()
    except (OSError, UnicodeDecodeError):
        raise CorpusRefused("secret_scan_unavailable",
                            f"cannot read the repository secret scan {SECRET_SCAN}")
    found = _PATTERN_LINE.findall(script)
    if len(found) != 1:
        raise CorpusRefused("secret_scan_unavailable",
                            f"{SECRET_SCAN} does not set exactly one secret-scan pattern")
    if _POSIX_BRACKET.search(found[0]):
        raise CorpusRefused("secret_scan_unavailable", "the secret-scan pattern uses a POSIX bracket "
                                                       "expression, which Python reads differently from grep")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            return re.compile(found[0])
    except (re.error, Warning):
        raise CorpusRefused("secret_scan_unavailable", "the secret-scan pattern does not compile as grep reads it")


_SPACES = re.compile(r"\s+")
#: Whitespace gaps adding up to this many screen columns on a line (a tab counted as 8) can push
#: the rest of a review line out of sight in an editor that does not wrap.
OPAQUE_GAP = 64
_GAP = re.compile(r"[ \t]+")
#: Gaps narrower than this are the single spaces of ordinary text, not a hiding place.
_WIDE = 2


def _hidden(character: str) -> bool:
    """A character that renders as nothing, as blank, or reorders what is around it."""
    category = unicodedata.category(character)
    return (category in _HIDDEN or (category == "Zs" and character != " ")
            or ord(character) in _INVISIBLE)


def _fold(text: str) -> str:
    """NFKC with case folding, the form deny entries and scanned text are compared in."""
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", text).casefold())


def _squash(text: str) -> str:
    """Any run of whitespace as one space, so the word "Acme Corp" matches "Acme\nCorp"."""
    return _SPACES.sub(" ", text)


def _mark(character: str) -> bool:
    """A combining mark that draws over the letter before it (``Mn`` or ``Me``)."""
    return unicodedata.category(character) in ("Mn", "Me")


def _without_marks(text: str) -> str:
    """``text`` decomposed (NFD) with every combining mark removed."""
    if text.isascii():
        return text
    return "".join(character for character in unicodedata.normalize("NFD", text) if not _mark(character))


def _json_unescape(text: str) -> str:
    def one(match: re.Match[str]) -> str:
        escape = match.group(1)
        return chr(int(escape[1:], 16)) if escape[0] == "u" else _ESCAPED[escape]
    decoded = _JSON_ESCAPE.sub(one, text)
    # Escaped surrogate pairs decode to two halves: join them.
    return decoded.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")


def _cached(function):
    """Cache ``function`` for short strings (keys, paths, words), not for large values."""
    cached = functools.lru_cache(maxsize=4096)(function)

    @functools.wraps(function)
    def wrapper(text: str):
        return cached(text) if len(text) <= _CACHE_LIMIT else function(text)
    return wrapper


@_cached
def _forms(text: str) -> tuple[str, ...]:
    """``text`` as scanned: also JSON-unescaped, percent-decoded and HTML-unescaped
    (up to three levels deep), each also without invisible characters in two ways
    (squashed: whitespace but a plain space removed too; spaced: whitespace kept),
    each of those also without combining marks, all folded. A string is a hit if
    any form matches, so neither way of removing invisible characters hides it."""
    seen = {text}
    frontier = [text]
    for _ in range(3):
        decoded = []
        for form in frontier:
            for decode in (_json_unescape, urllib.parse.unquote, html.unescape):
                result = decode(form)
                if result not in seen:
                    seen.add(result)
                    decoded.append(result)
        frontier = decoded
    folded = set()
    for form in seen:
        # Squashed: every invisible character removed, whitespace such as a
        # newline or a no-break space included, so "Ac\u2009me" reads "Acme".
        squashed = "".join(character for character in form if not _hidden(character))
        # Spaced: whitespace kept, so "Acme\u200b\nCorp" reads "Acme\nCorp" and
        # squashes to "acme corp" rather than "acmecorp".
        spaced = "".join(character for character in form
                         if character.isspace() or not _hidden(character))
        for variant in {form, squashed, spaced, _without_marks(squashed), _without_marks(spaced)}:
            folded.add(_fold(variant))
    return tuple(sorted(folded))


class _Glob:
    """One deny-list path entry, searched for anywhere in a string.

    A glob is compiled to a sequence of fixed-length chunks (literal
    characters, ``?`` and character classes, each one character) joined by
    stars. A backtracking regular expression with a star in it takes time
    quadratic in the string's length when searched unanchored (for example
    ``a[^/]*b`` against a megabyte of ``a``), so the stars are not left to the
    regex engine: each chunk is found with a regex holding no quantifier, and
    the chunks are chained left to right in one pass per chunk. The search
    takes time linear in the string's length and constant memory.
    """

    def __init__(self, entry: str) -> None:
        self.entry = entry
        pattern = _fold(entry).replace("\\", "/")
        self.literal: re.Pattern[str] | None = None
        self.chunks: list[tuple[re.Pattern[str], int, re.Pattern[str] | None]] = []
        if not _GLOB_CHARS & set(pattern):
            # A path: a literal substring starting at a path-segment boundary.
            # A trailing / also matches the end of a segment, as in /srv/acme-corp.
            boundary = r"(?<![\w.~-])" if re.match(r"[\w.~-]", pattern) else ""
            if pattern.endswith("/") and pattern.strip("/"):
                ending = r"(?:/|(?![\w.~-]))"
                pattern = pattern.rstrip("/")
            else:
                ending = ""
            self.literal = re.compile(boundary + re.escape(pattern) + ending)
            return
        spaced = " " in pattern
        # What a star or ``?`` may not cross: / and \ and whitespace (spaces
        # excepted when the glob itself holds one). ``**`` crosses all but a newline.
        segment = re.compile(r"[/\\]|[^\S ]" if spaced else r"[/\\\s]")
        anything = re.compile(r"[\n\r]")
        one = r"(?:[^/\\\s]| )" if spaced else r"[^/\\\s]"
        tokens: list[Any] = []  # an atom's regex text, or a star's separator pattern
        index = 0
        while index < len(pattern):
            character = pattern[index]
            if character == "*":
                end = index
                while end < len(pattern) and pattern[end] == "*":
                    end += 1
                star = segment
                if end - index > 1:
                    star = anything
                    if end < len(pattern) and pattern[end] == "/":
                        end += 1  # **/ is any prefix, including none
                if tokens and isinstance(tokens[-1], re.Pattern):
                    if star is anything:
                        tokens[-1] = anything
                else:
                    tokens.append(star)
                index = end
                continue
            if character == "?":
                tokens.append(one)
                index += 1
                continue
            if character == "[":
                atom, index = self._bracket(pattern, index)
                tokens.append(atom)
                continue
            tokens.append(re.escape(character))
            index += 1
        # Unanchored: a star at either end matches the empty string.
        while tokens and isinstance(tokens[0], re.Pattern):
            tokens.pop(0)
        while tokens and isinstance(tokens[-1], re.Pattern):
            tokens.pop()
        atoms: list[str] = []
        separator: re.Pattern[str] | None = None
        for token in [*tokens, None] if tokens else []:
            if isinstance(token, str):
                atoms.append(token)
                continue
            self.chunks.append((re.compile("(?=" + "".join(atoms) + ")"), len(atoms), separator))
            atoms, separator = [], token

    @staticmethod
    def _bracket(pattern: str, index: int) -> tuple[str, int]:
        """A character class as :mod:`fnmatch` reads one; an unclosed ``[`` is literal."""
        end = index + 1
        if end < len(pattern) and pattern[end] == "!":
            end += 1
        if end < len(pattern) and pattern[end] == "]":
            end += 1
        while end < len(pattern) and pattern[end] != "]":
            end += 1
        if end >= len(pattern):
            return re.escape("["), index + 1
        body = pattern[index + 1:end]
        negate = body.startswith("!")
        if negate:
            body = body[1:]
        body = "".join("\\" + character if character in "\\[]^&~|" else character for character in body)
        atom = "[" + ("^" if negate else "") + body + "]"
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                re.compile(atom)
        except (re.error, Warning):
            return re.escape("["), index + 1
        return atom, end + 1

    def search(self, text: str) -> bool:
        if self.literal is not None:
            return self.literal.search(text) is not None
        if not self.chunks:
            return True  # only stars: matches anything
        first, first_length, _ = self.chunks[0]
        ends: Iterator[int] = (match.start() + first_length for match in first.finditer(text))
        for chunk, length, separator in self.chunks[1:]:
            ends = self._after(text, ends, chunk, length, separator)
        return next(ends, None) is not None

    @staticmethod
    def _after(text: str, ends: Iterator[int], chunk: re.Pattern[str], length: int,
               separator: re.Pattern[str]) -> Iterator[int]:
        """The end of every occurrence of ``chunk`` a star reaches from one of ``ends``.

        ``ends`` is increasing. A star from ``e`` reaches ``q`` if no separator
        lies in ``text[e:q]``; checking the latest ``e`` at or before ``q``
        suffices. ``bound`` is the first separator at or after that ``e``.
        """
        pending = next(ends, None)
        if pending is None:
            return
        latest, bound = -1, -1
        for match in chunk.finditer(text, pending):
            start = match.start()
            while pending is not None and pending <= start:
                latest = pending
                if latest > bound:
                    found = separator.search(text, latest)
                    bound = found.start() if found else len(text)
                pending = next(ends, None)
            if start <= bound:
                yield start + length
            elif pending is None:
                return


def _glob_forms(text: str) -> Iterator[str]:
    """Each scanned form, also with ``\\`` read as ``/`` and with shell escapes (``Acme\\ Corp``) removed."""
    for form in _forms(text):
        yield form
        if "\\" in form:
            yield form.replace("\\", "/")
            yield _SHELL_ESCAPE.sub(r"\1", form)


@dataclass(frozen=True)
class DenyList:
    """``.anvil-corpus-deny``: one entry a line, ``#`` comments.

    Entries and every scanned string are compared after NFKC normalisation and
    case folding, and strings are also scanned JSON-unescaped, percent-decoded,
    HTML-unescaped, without invisible characters (both with whitespace removed
    too and with it kept, a hit in either counting once) and without combining
    marks.

    An entry holding ``*``, ``?`` or ``[`` is a path glob, searched for
    anywhere in every string and key, also with ``\\`` read as ``/``: ``**/``
    is any prefix, including none; ``*`` is any run of characters but ``/``,
    ``\\`` and whitespace (it crosses spaces if the glob holds a space); ``?``
    is one such character; ``[...]`` is a character class. An entry holding
    ``/`` but no wildcard is a path, a substring starting at a path-segment
    boundary. Any other entry is a word, matched anywhere in any string or key.
    The deny list is an aid, not the control: see the review header.
    """

    words: tuple[str, ...] = ()
    globs: tuple[str, ...] = ()

    @classmethod
    def parse(cls, text: str) -> "DenyList":
        words, globs = [], []
        for line in text.splitlines():
            entry = line.strip()
            if not entry or entry.startswith("#"):
                continue
            if any(character in entry for character in "/*?["):
                globs.append(entry)
            else:
                words.append(_squash(_fold(entry)))
        return cls(tuple(words), tuple(globs))

    @functools.cached_property
    def _folded_words(self) -> tuple[tuple[str, frozenset[str]], ...]:
        return tuple((word, frozenset(_squash(form) for form in _forms(word))) for word in self.words)

    @functools.cached_property
    def _compiled(self) -> tuple[_Glob, ...]:
        return tuple(_Glob(entry) for entry in self.globs)

    def word_hits(self, text: str) -> list[str]:
        forms = {_squash(form) for form in _forms(text)}
        return [word for word, spellings in self._folded_words
                if any(spelling in form for spelling in spellings for form in forms)]

    def glob_hits(self, text: str) -> list[str]:
        if not self.globs:
            return []
        forms = list(_glob_forms(text))
        return [glob.entry for glob in self._compiled if any(glob.search(form) for form in forms)]


def load_deny(path: Path | None, repository: Path) -> DenyList:
    """``path`` when given (it must exist), else ``.anvil-corpus-deny`` at the repository root."""
    candidate = path if path is not None else Path(repository) / DENY_FILE
    # A dangling symlink is a deny list that cannot be read, not a missing one.
    if path is None and not candidate.exists() and not candidate.is_symlink():
        return DenyList()
    try:
        return DenyList.parse(candidate.read_text())
    except (OSError, UnicodeDecodeError):
        raise CorpusRefused("deny_list_unavailable", f"cannot read the deny list {candidate}")


# The content a corpus entry holds


def load_content(archive: bytes) -> dict[str, Any]:
    """Verify a recording archive and return what a corpus entry would hold.

    The content is the archive's recording document, unchanged, and its
    recording ID, so the entry rebuilds into an archive whose hashes verify.
    """
    try:
        recording, _, artifacts = validate_recording_archive(archive)
        manifest, _ = import_bundle(archive)
    except ValueError:
        raise CorpusRefused("invalid_recording", "the archive does not verify as a sealed recording")
    if artifacts or recording["manifest"].get("artifacts"):
        raise CorpusRefused("invalid_recording", "a run with artifacts cannot be exported to a corpus")
    content = {"recording_id": manifest["recording_id"], "recording": manifest["recording"]}
    for value in (content["recording_id"], content["recording"].get("run_id")):
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise CorpusRefused("invalid_recording", "the recording identifiers are not canonical UUIDs")
    content_hash(content)
    return content


def content_hash(content: Any) -> str:
    try:
        return canonical_hash(content)
    except CanonicalizationError:
        raise CorpusRefused("invalid_recording", "the run holds a value with no canonical JSON form")


def _leaves(value: Any, path: tuple = ()) -> Iterator[tuple[tuple, Any]]:
    """Every JSON leaf, depth first, object keys sorted. Empty containers are leaves."""
    if isinstance(value, dict) and value:
        for key in sorted(value):
            yield from _leaves(value[key], (*path, key))
    elif isinstance(value, list) and value:
        for index, child in enumerate(value):
            yield from _leaves(child, (*path, index))
    else:
        yield path, value


def _visible(text: str, marks: bool = False) -> str:
    """Escape every character that could hide or reorder what a reader sees.

    With ``marks``, also escape every combining mark that follows a letter
    (or another such mark), as in a deny-list match spelled ``A\u0336cme``.
    Only ever applied to JSON text, where such characters can occur only
    inside strings, so the escape keeps the JSON equal.
    """
    out = []
    after_letter = False
    for character in text:
        if _hidden(character) or (marks and after_letter and _mark(character)):
            code = ord(character)
            if code > 0xFFFF:
                code -= 0x10000
                out.append(f"\\u{0xD800 + (code >> 10):04x}\\u{0xDC00 + (code & 0x3FF):04x}")
            else:
                out.append(f"\\u{code:04x}")
            after_letter = after_letter and _mark(character)
        else:
            out.append(character)
            after_letter = character.isalpha()
    return "".join(out)


def _json(value: Any, marks: bool = False) -> str:
    return _visible(json.dumps(value, ensure_ascii=False), marks)


def render_path(path: tuple, marks: bool = False) -> str:
    """A leaf's location as the review shows it: a JSON array of keys and indexes."""
    return _json(list(path), marks)


def _code(text: str) -> str:
    text = _visible(text)
    ticks = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (ticks + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _as_text_block(value: Any, marks: bool = False) -> bool:
    return (isinstance(value, str) and "\n" in value
            and all(character == "\n" or not _hidden(character) for character in value)
            and (not marks or _visible(value, marks=True) == value))


def _gutter(text_lines: list[str]) -> list[str]:
    """A multi-line value's rows: each line behind the gutter, long blank runs as one marker."""
    rows: list[str] = []
    blank = 0
    for line in [*text_lines, None]:
        if line == "":
            blank += 1
            continue
        if blank > _BLANK_RUN:
            rows.append(f"  ~ [{blank} blank lines]")
        else:
            rows += [GUTTER] * blank
        blank = 0
        if line is not None:
            rows.append(GUTTER + line)
    return rows


def _opaque(text: str) -> bool:
    """Content a reviewer cannot practically read; see the Unreadable content section."""
    if any(len(line) > OPAQUE_LINE for line in text.split("\n")):
        return True
    for line in text.split("\n"):
        widths = (run.count(" ") + 8 * run.count("\t") for run in _GAP.findall(line))
        if sum(width for width in widths if width >= _WIDE) >= OPAQUE_GAP:
            return True
    if _HEX_RUN.search(text):
        return True

    def mixed(run: str) -> bool:
        return (any(c.isupper() for c in run) and any(c.islower() for c in run)
                and any(c.isdigit() for c in run))

    for candidate in (text, re.sub(r"\r?\n", "", text)):
        for match in _BLOB.finditer(candidate):
            if mixed(match.group(0)):
                return True
    run: list[str] = []
    total = 0
    for piece in _WRAP_SPLIT.split(text):
        piece = piece.strip("\"'`()[]{}<>,;:")
        if len(piece) >= _WRAP_MIN_PIECE and _WRAP_PIECE.fullmatch(piece):
            run.append(piece)
            total += len(piece)
            if total >= _WRAP_MIN_TOTAL and mixed("".join(run)):
                return True
        else:
            run, total = [], 0
    return any(max(len(segment) for segment in match.groups()) >= _JWT_MIN_SEGMENT
               for match in _JWT.finditer(text))


def _digest_field(path: tuple, value: Any) -> bool:
    """A recording's own digest: 64 lower-case hex digits under a ``sha256`` or ``*_sha256`` key."""
    key = path[-1] if path else None
    return (isinstance(key, str) and (key == "sha256" or key.endswith("_sha256"))
            and isinstance(value, str) and _DIGEST.fullmatch(value) is not None)


# Findings


@dataclass
class Findings:
    secrets: list[tuple[tuple, str]] = field(default_factory=list)
    deny: list[tuple[tuple, str]] = field(default_factory=list)
    redacted: list[tuple] = field(default_factory=list)
    files: set[str] = field(default_factory=set)
    hosts: set[str] = field(default_factory=set)
    paths: set[str] = field(default_factory=set)
    emails: set[str] = field(default_factory=set)
    opaque: list[tuple] = field(default_factory=list)
    flags: dict[tuple, list[str]] = field(default_factory=dict)


def _pointer(tokens: tuple) -> str:
    return "".join("/" + str(token).replace("~", "~0").replace("/", "~1") for token in tokens)


def _declared_redactions(content: dict) -> dict[int, list[str]]:
    events = content.get("recording", {}).get("events") if isinstance(content.get("recording"), dict) else None
    declared: dict[int, list[str]] = {}
    for index, event in enumerate(events if isinstance(events, list) else []):
        payload = event.get("payload") if isinstance(event, dict) else None
        pointers = payload.get("redactions") if isinstance(payload, dict) else None
        if isinstance(pointers, list):
            declared[index] = [pointer for pointer in pointers if isinstance(pointer, str)]
    return declared


def inspect(content: dict, *, secrets: re.Pattern[str], deny: DenyList) -> Findings:
    """Everything review marks and summarises, and add refuses on."""
    findings = Findings()
    declared = _declared_redactions(content)
    for path, value in _leaves(content):
        flags = []
        strings = [token for token in path if isinstance(token, str)]
        if isinstance(value, str):
            strings.append(value)
        # Redaction: the marker, or a pointer the event's payload declares redacted.
        redacted = isinstance(value, str) and MARKER in value
        if path[:2] == ("recording", "events") and len(path) > 4 and path[3] == "payload":
            pointer = _pointer(path[4:])
            redacted = redacted or any(pointer == item or pointer.startswith(item + "/")
                                       for item in declared.get(path[2], []))
        if redacted:
            flags.append("redacted")
            findings.redacted.append(path)
        matches = [match.group(0) for text in strings for match in secrets.finditer(text)]
        if matches:
            flags.append("secret-scan")
            findings.secrets.append((path, matches[0][:6] + "..."))
        if any(_opaque(text) for text in (strings[:-1] if _digest_field(path, value) else strings)):
            flags.append("opaque")
            findings.opaque.append(path)
        if isinstance(value, str):
            if path and path[-1] in _FILE_KEYS and path[:2] == ("recording", "events"):
                findings.files.add(value)
            for match in _URL_HOST.finditer(value):
                findings.hosts.add(match.group(1).lower())
            for match in _EMAIL.finditer(value):
                findings.emails.add(match.group(0))
                findings.hosts.add(match.group(1).lower())
            for match in _PATH.finditer(value):
                findings.paths.add(match.group(1))
        hits = [word for text in strings for word in deny.word_hits(text)]
        hits += [pattern for text in strings for pattern in deny.glob_hits(text)]
        if hits:
            flags.append("deny-list")
            findings.deny.append((path, hits[0]))
        if flags:
            findings.flags[path] = flags
    return findings


# The review file


def _bullets(items) -> list[str]:
    items = sorted(items)
    return [f"- {_code(item)}" for item in items] if items else ["- none"]


def render_review(content: dict, *, secrets: re.Pattern[str], deny: DenyList) -> str:
    """The review file for ``content``. :func:`parse_review` recovers ``content`` from it."""
    digest = content_hash(content)
    findings = inspect(content, secrets=secrets, deny=deny)
    recording = content.get("recording") if isinstance(content.get("recording"), dict) else {}
    manifest = recording.get("manifest") if isinstance(recording.get("manifest"), dict) else {}
    events = recording.get("events") if isinstance(recording.get("events"), list) else []
    run_id = str(recording.get("run_id"))
    lines = [
        f"# Corpus review: run {_code(run_id)}",
        "",
        "This file shows every field `anvil corpus add` would commit for this run, and",
        "nothing is committed that is not shown here. It holds the run's content: keep it",
        "out of the repository. It is plain text, not Markdown: read it in a text editor",
        "or pager, never a Markdown preview.",
        "",
        "The deny list and the unreadable-content flags below are aids: your review is the",
        "control. They do not catch everything. Known gaps: look-alike letters from other",
        "scripts (a Cyrillic `\u0430` for a Latin `a`), words encoded in base64 or in more",
        "than three levels of URL encoding, and words split across fields. Read every field.",
        "",
        f"- Run: {_code(run_id)}",
        f"- Recording: {_code(str(content.get('recording_id')))}",
        f"- Capture: {_code(str(manifest.get('capture_completeness')))}, {len(events)} events",
        f"- Content SHA-256: `{digest}`",
        "",
        f"## Secret-scan matches ({len(findings.secrets)})",
        "",
        "Strings matching the pattern `scripts/verify.sh` scans for. `add` refuses the run.",
        "",
        *([f"- {render_path(path)}: {_code(preview)}" for path, preview in findings.secrets] or ["- none"]),
        "",
        f"## Deny-list matches ({len(findings.deny)})",
        "",
        f"Fields mentioning a word or path in `{DENY_FILE}`. `add` refuses the run.",
        "",
        *([f"- {render_path(path)}: {_code(term)}" for path, term in findings.deny] or ["- none"]),
        "",
        f"## Unreadable content ({len(findings.opaque)})",
        "",
        f"Fields with a line over {OPAQUE_LINE} characters, whitespace gaps adding up to {OPAQUE_GAP} or more columns,",
        "64 or more hex digits in a row,",
        "a base64-like run (on one line or wrapped over lines), or a JWT-shaped value:",
        "neither you nor the secret scan can read them as they are: review by hand, decoded.",
        "`add` refuses the run unless `--allow-opaque RUN_ID` names it.",
        "",
        *([f"- {render_path(path)}" for path in findings.opaque] or ["- none"]),
        "",
        f"## Redactions ({len(findings.redacted)})",
        "",
        f"Fields the recorder or server replaced with `{MARKER}`, or declared redacted.",
        "",
        *([f"- {render_path(path)}" for path in findings.redacted] or ["- none"]),
        "",
        "## Summary",
        "",
        "### Files touched",
        "",
        *_bullets(findings.files),
        "",
        "### Hosts mentioned",
        "",
        *_bullets(findings.hosts),
        "",
        "### Paths mentioned",
        "",
        *_bullets(findings.paths),
        "",
        "### Email addresses mentioned",
        "",
        *_bullets(findings.emails),
        "",
        CONTENT_HEADING,
        "",
        "> One entry per field: its location as a JSON array of keys and indexes, its",
        "> marks, then its JSON value, or for multi-line text each line behind",
        f"> `{GUTTER}`, with a run of more than {_BLANK_RUN} empty lines shown as",
        "> `  ~ [N blank lines]`. Characters that could hide text (every control,",
        "> format, private-use, unassigned and line or paragraph separator character,",
        "> non-ASCII spaces, variation selectors and blank fillers) are shown as `\\u`",
        "> escapes, as are combining marks after a letter in a deny-list match.",
    ]
    group: Any = _UNSET
    for path, value in _leaves(content):
        current = path[2] if path[:2] == ("recording", "events") and len(path) > 2 else None
        if current != group:
            if current is None:
                heading = "### Recording, manifest and hashes"
            else:
                event = events[current] if isinstance(events[current], dict) else {}
                heading = (f"### Event {current + 1} of {len(events)}: {_json(event.get('type'))}"
                           f" (sequence {_json(event.get('sequence'))})")
            lines += ["", heading, ""]
            group = current
        flags = findings.flags.get(path, [])
        marks = "".join(f" [{flag}]" for flag in flags)
        escape = "deny-list" in flags
        location = render_path(path, escape)
        if _as_text_block(value, escape):
            text_lines = value.split("\n")
            lines.append(f"- {location}{marks} = text ({len(text_lines)} lines):")
            lines += _gutter(text_lines)
        else:
            lines.append(f"- {location}{marks} = {_json(value, escape)}")
    lines += [
        "",
        APPROVAL_HEADING,
        "",
        "Nothing is exported until you approve this exact content. If every field above",
        "may be committed, run:",
        "",
        "```sh",
        f"anvil corpus add <run> --review <review folder> --repo <repository> "
        f"--approve {run_id}:{digest}",
        "```",
        "",
    ]
    if findings.secrets or findings.deny:
        lines += ["`add` will refuse this run: it has secret-scan or deny-list matches.", ""]
    return "\n".join(lines)


def _rebuild(entries: list[tuple[list, Any]]) -> Any:
    def bad() -> CorpusRefused:
        return CorpusRefused("changed_since_review", "the review file is not well formed")

    root: Any = _UNSET
    explicit: set[int] = set()  # containers shown as empty leaves: nothing may go under them
    for path, value in entries:
        if not path:
            if root is not _UNSET:
                raise bad()
            root = value
            explicit.add(id(value))
            continue
        if root is _UNSET:
            root = {} if isinstance(path[0], str) else []
        node = root
        for position, token in enumerate(path):
            if id(node) in explicit:
                raise bad()
            last = position == len(path) - 1
            if isinstance(node, dict) and isinstance(token, str):
                if token in node:
                    if last:
                        raise bad()
                    node = node[token]
                    continue
            elif isinstance(node, list) and type(token) is int:
                if token < len(node):
                    if last:
                        raise bad()
                    node = node[token]
                    continue
                if token != len(node):
                    raise bad()
            else:
                raise bad()
            if last:
                child = value
                if isinstance(value, (dict, list)):
                    explicit.add(id(value))
            else:
                following = path[position + 1]
                child = {} if isinstance(following, str) else []
            if isinstance(node, dict):
                node[token] = child
            else:
                node.append(child)
            node = child
    if root is _UNSET:
        raise bad()
    return root


def parse_review(text: str) -> tuple[Any, str]:
    """Recover the content a review file shows, and its hash.

    Refuses (``changed_since_review``) a file that is not exactly the shape
    :func:`render_review` writes, or whose stated hash is not the hash of the
    content it shows.
    """
    def bad() -> CorpusRefused:
        return CorpusRefused("changed_since_review", "the review file is not well formed")

    lines = text.split("\n")
    try:
        start = lines.index(CONTENT_HEADING)
    except ValueError:
        raise bad()
    stated = _HASH_LINE.findall("\n".join(lines[:start]))
    if len(stated) != 1:
        raise bad()
    decoder = json.JSONDecoder()
    entries: list[tuple[list, Any]] = []
    index = start + 1
    while True:
        if index >= len(lines):
            raise bad()
        line = lines[index]
        index += 1
        if line == APPROVAL_HEADING:
            break
        if line == "" or line.startswith("### ") or line.startswith("> "):
            continue
        if not line.startswith("- "):
            raise bad()
        try:
            path, end = decoder.raw_decode(line, 2)
        except ValueError:
            raise bad()
        flags = _FLAGS.match(line, end)
        if not isinstance(path, list) or flags is None:
            raise bad()
        rest = line[flags.end():]
        header = _TEXT_HEADER.fullmatch(rest)
        if header:
            count = int(header.group(1))
            text_lines: list[str] = []
            while len(text_lines) < count:
                if index >= len(lines):
                    raise bad()
                row = lines[index]
                index += 1
                if row.startswith(GUTTER):
                    text_lines.append(row[len(GUTTER):])
                    continue
                blank = _BLANK_MARK.fullmatch(row)
                if blank is None or not _BLANK_RUN < int(blank.group(1)) <= count - len(text_lines):
                    raise bad()
                text_lines += [""] * int(blank.group(1))
            value = "\n".join(text_lines)
        else:
            try:
                value, used = decoder.raw_decode(rest)
            except (ValueError, RecursionError):
                raise bad()
            if used != len(rest):
                raise bad()
        entries.append((path, value))
    content = _rebuild(entries)
    digest = content_hash(content)
    if digest != stated[0]:
        raise CorpusRefused("changed_since_review", "the review file does not show the content it names")
    return content, digest


# Approval and export


def git_author(cwd: Path) -> str | None:
    """``Name <email>`` as git would record the author, or ``None``. Reads nothing else."""
    def config(key: str) -> str | None:
        try:
            result = subprocess.run(["git", "config", "--get", key], cwd=cwd, capture_output=True,
                                    text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout.strip() or None if result.returncode == 0 else None

    name = os.environ.get("GIT_AUTHOR_NAME") or config("user.name")
    email = os.environ.get("GIT_AUTHOR_EMAIL") or config("user.email")
    return f"{name} <{email}>" if name and email else None


def _pretty(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()


def build_entry(archive: bytes, *, approval: str | None, review: bytes | None,
                secrets: re.Pattern[str], deny: DenyList, approver: str | None,
                allow_opaque: str | None = None) -> tuple[str, dict[str, bytes]]:
    """The corpus entry files for an approved run, or :class:`CorpusRefused`."""
    content = load_content(archive)
    run_id = content["recording"]["run_id"]
    digest = content_hash(content)
    approved = _APPROVAL.fullmatch(approval or "")
    if approved is None or approved.group(1) != run_id:
        raise CorpusRefused("not_approved", "approve with --approve RUN_ID:CONTENT_SHA256, "
                                            "as the run's review file gives it")
    if review is None:
        raise CorpusRefused("not_reviewed", "run `anvil corpus review` first, and read the review")
    if approved.group(2) != digest:
        raise CorpusRefused("changed_since_review", "the run's content is not the content approved")
    try:
        text = review.decode()
    except UnicodeDecodeError:
        raise CorpusRefused("changed_since_review", "the review file is not well formed")
    shown, shown_digest = parse_review(text)
    if shown_digest != digest:
        raise CorpusRefused("changed_since_review", "the review file shows other content than the run's")
    # Checked before the review is compared, so a deny-list entry added since
    # review is reported as what it is.
    findings = inspect(shown, secrets=secrets, deny=deny)
    if findings.secrets:
        raise CorpusRefused("secret_scan_match", f"{len(findings.secrets)} fields match the repository "
                                                 "secret scan; see the review")
    if findings.deny:
        raise CorpusRefused("deny_list_match", f"{len(findings.deny)} fields match the deny list; "
                                               "see the review")
    if findings.opaque and allow_opaque != run_id:
        raise CorpusRefused("opaque_content", f"{len(findings.opaque)} fields hold content too long or "
                                              "opaque to read; review them by hand, then pass "
                                              "--allow-opaque RUN_ID")
    if text != render_review(content, secrets=secrets, deny=deny):
        raise CorpusRefused("changed_since_review", "the review file differs from a review of the run "
                                                    "as it is now; review it again")
    if not approver:
        raise CorpusRefused("no_approver", "no approver: set the git author (user.name and "
                                           "user.email) or pass --approver")
    entry = {"corpus_entry_version": ENTRY_VERSION, "fixture_id": run_id, "content_sha256": digest,
             "approval": {"approver": approver, "approved_at": _now(), "content_sha256": digest,
                          "review_sha256": hashlib.sha256(review).hexdigest()},
             "content": shown}
    manifest = {"manifest_version": "1", "canonicalization": "RFC8785",
                "fixtures": [{"id": run_id, "file": ENTRY_FILE, "sha256": canonical_hash(entry)}]}
    files = {ENTRY_FILE: _pretty(entry), MANIFEST_FILE: _pretty(manifest)}
    for data in files.values():
        written = data.decode()
        if secrets.search(written):
            raise CorpusRefused("secret_scan_match", "the entry would match the repository secret scan")
        if deny.word_hits(written):
            raise CorpusRefused("deny_list_match", "the entry, approval included, mentions a deny-list word")
    return run_id, files


def write_entry(corpus: Path, run_id: str, files: dict[str, bytes]) -> Path:
    """Write a new entry folder ``<corpus>/<run_id>``; an existing entry is never touched."""
    target = corpus / run_id
    if target.exists() or target.is_symlink():
        raise CorpusRefused("already_in_corpus", "the run is already in the corpus, and published "
                                                 "entries are never edited")
    corpus.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{run_id}.", dir=corpus))
    try:
        for name, data in files.items():
            (staging / name).write_bytes(data)
            os.chmod(staging / name, 0o644)
        os.chmod(staging, 0o755)
        if target.exists() or target.is_symlink():
            raise CorpusRefused("already_in_corpus", "the run is already in the corpus")
        try:
            os.rename(staging, target)
        except OSError as error:
            # A concurrent add renamed its entry into place first.
            if error.errno in (errno.EEXIST, errno.ENOTEMPTY) or target.exists() or target.is_symlink():
                raise CorpusRefused("already_in_corpus", "the run is already in the corpus")
            raise
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return target


# Verification of a committed corpus


def _entry_problem(directory: Path) -> str | None:
    names = sorted(path.name for path in directory.iterdir())
    if names != sorted([ENTRY_FILE, MANIFEST_FILE]):
        return "holds files other than manifest.json and recording.json"
    try:
        manifest = json.loads((directory / MANIFEST_FILE).read_text())
        entry = json.loads((directory / ENTRY_FILE).read_text())
    except (OSError, ValueError):
        return "is not JSON"
    run_id = directory.name
    listed = manifest.get("fixtures") if isinstance(manifest, dict) else None
    if (not isinstance(listed, list) or len(listed) != 1 or not isinstance(listed[0], dict)
            or manifest != {"manifest_version": "1", "canonicalization": "RFC8785",
                            "fixtures": [{"id": run_id, "file": ENTRY_FILE, "sha256": listed[0].get("sha256")}]}):
        return "has a malformed manifest"
    try:
        if canonical_hash(entry) != manifest["fixtures"][0]["sha256"]:
            return "does not match its canonical hash"
    except CanonicalizationError:
        return "has no canonical form"
    if not isinstance(entry, dict) or set(entry) != {"corpus_entry_version", "fixture_id", "content_sha256",
                                                     "approval", "content"}:
        return "has unexpected fields"
    content, approval = entry["content"], entry["approval"]
    if (entry["corpus_entry_version"] != ENTRY_VERSION or entry["fixture_id"] != run_id
            or not isinstance(content, dict) or set(content) != {"recording_id", "recording"}
            or not isinstance(content["recording"], dict) or content["recording"].get("run_id") != run_id):
        return "does not name its run"
    if canonical_hash(content) != entry["content_sha256"]:
        return "does not match its content hash"
    if (not isinstance(approval, dict)
            or set(approval) != {"approver", "approved_at", "content_sha256", "review_sha256"}
            or approval["content_sha256"] != entry["content_sha256"]
            or not isinstance(approval["approver"], str) or not approval["approver"].strip()
            or not isinstance(approval["approved_at"], str)
            or re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", approval["approved_at"]) is None
            or not isinstance(approval["review_sha256"], str)
            or re.fullmatch(r"[0-9a-f]{64}", approval["review_sha256"]) is None):
        return "has no valid approval"
    try:
        validate_recording_archive(export_bundle(str(content["recording_id"]), {}, content["recording"]))
    except (ValueError, TypeError, KeyError):
        return "does not verify as a sealed recording"
    return None


def verify_corpus(root: Path) -> list[str]:
    """Verify every entry under ``root``; return their run IDs. Raises ``ValueError``."""
    root = Path(root)
    if not root.is_dir():
        raise ValueError(f"{root} is not a corpus folder")
    verified = []
    for child in sorted(root.iterdir()):
        if child.is_file() and not child.is_symlink() and child.name == "README.md":
            continue
        if not child.is_dir() or child.is_symlink():
            raise ValueError(f"{child.name}: not a corpus entry folder")
        problem = _entry_problem(child)
        if problem is not None:
            raise ValueError(f"{child.name}: {problem}")
        verified.append(child.name)
    return verified
