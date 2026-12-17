"""Review and approve recorded sessions before they enter a corpus (#467).

A corpus in this repository must hold no employer data and no real secrets, so
a sealed run reaches it in two steps:

``anvil corpus review`` renders the run as a review file: every field the
export would hold, one line (or one fenced block) per JSON leaf, with
redactions, secret-scan matches and deny-list matches marked, and a summary of
files touched, hosts, paths and email addresses mentioned.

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

import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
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


class CorpusRefused(Exception):
    """The corpus step refused; ``code`` is stable, the message never repeats run content."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# The repository's secret scan and the deny list


def find_repository(start: Path) -> Path | None:
    """The nearest directory at or above ``start`` holding ``scripts/verify.sh``."""
    path = Path(os.path.abspath(start))
    for candidate in (path, *path.parents):
        if (candidate / SECRET_SCAN).is_file():
            return candidate
    return None


def secret_pattern(repository: Path) -> re.Pattern[str]:
    """The credential pattern ``scripts/verify.sh`` scans every tracked file for."""
    try:
        script = (Path(repository) / SECRET_SCAN).read_text()
    except (OSError, UnicodeDecodeError):
        raise CorpusRefused("secret_scan_unavailable",
                            f"cannot read the repository secret scan {SECRET_SCAN}")
    found = _PATTERN_LINE.findall(script)
    if len(found) != 1:
        raise CorpusRefused("secret_scan_unavailable",
                            f"{SECRET_SCAN} does not set exactly one secret-scan pattern")
    try:
        return re.compile(found[0])
    except re.error:
        raise CorpusRefused("secret_scan_unavailable", "the secret-scan pattern does not compile")


@dataclass(frozen=True)
class DenyList:
    """``.anvil-corpus-deny``: one entry a line, ``#`` comments.

    An entry holding ``/``, ``*``, ``?`` or ``[`` is a path glob, matched with
    :func:`fnmatch.fnmatchcase` (``*`` crosses ``/``) against every file and
    path the run mentions. Any other entry is a word, matched case-insensitively
    anywhere in any string or key.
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
                words.append(entry.casefold())
        return cls(tuple(words), tuple(globs))

    def word_hits(self, text: str) -> list[str]:
        folded = text.casefold()
        return [word for word in self.words if word in folded]

    def glob_hits(self, path: str) -> list[str]:
        return [pattern for pattern in self.globs if fnmatch.fnmatchcase(path, pattern)]


def load_deny(path: Path | None, repository: Path) -> DenyList:
    """``path`` when given (it must exist), else ``.anvil-corpus-deny`` at the repository root."""
    candidate = path if path is not None else Path(repository) / DENY_FILE
    if path is None and not candidate.exists():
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


def _visible(text: str) -> str:
    """Escape every character that could hide or reorder what a reader sees.

    Only ever applied to JSON text, where such characters can occur only
    inside strings, so the escape keeps the JSON equal.
    """
    out = []
    for character in text:
        category = unicodedata.category(character)
        if category in _HIDDEN or (category == "Zs" and character != " "):
            code = ord(character)
            if code > 0xFFFF:
                code -= 0x10000
                out.append(f"\\u{0xD800 + (code >> 10):04x}\\u{0xDC00 + (code & 0x3FF):04x}")
            else:
                out.append(f"\\u{code:04x}")
        else:
            out.append(character)
    return "".join(out)


def _json(value: Any) -> str:
    return _visible(json.dumps(value, ensure_ascii=False))


def render_path(path: tuple) -> str:
    """A leaf's location as the review shows it: a JSON array of keys and indexes."""
    return _json(list(path))


def _code(text: str) -> str:
    text = _visible(text)
    ticks = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (ticks + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _as_text_block(value: Any) -> bool:
    return (isinstance(value, str) and "\n" in value
            and all(character in "\n\t" or unicodedata.category(character) not in _HIDDEN
                    and not (unicodedata.category(character) == "Zs" and character != " ")
                    for character in value))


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
        mentioned: list[str] = []
        if isinstance(value, str):
            if path and path[-1] in _FILE_KEYS and path[:2] == ("recording", "events"):
                findings.files.add(value)
                mentioned.append(value)
            for match in _URL_HOST.finditer(value):
                findings.hosts.add(match.group(1).lower())
            for match in _EMAIL.finditer(value):
                findings.emails.add(match.group(0))
                findings.hosts.add(match.group(1).lower())
            for match in _PATH.finditer(value):
                findings.paths.add(match.group(1))
                mentioned.append(match.group(1))
        hits = [word for text in strings for word in deny.word_hits(text)]
        hits += [pattern for candidate in mentioned for pattern in deny.glob_hits(candidate)]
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
        "out of the repository.",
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
        "> marks, then its JSON value, or its text in a fenced block. Characters that",
        "> could hide text are shown as `\\u` escapes.",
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
        marks = "".join(f" [{flag}]" for flag in findings.flags.get(path, []))
        if _as_text_block(value):
            ticks = max((len(run) for run in re.findall(r"`+", value)), default=0)
            fence = "`" * max(3, ticks + 1)
            text_lines = value.split("\n")
            lines.append(f"- {render_path(path)}{marks} = text ({len(text_lines)} lines):")
            lines += [fence, *text_lines, fence]
        else:
            lines.append(f"- {render_path(path)}{marks} = {_json(value)}")
    lines += [
        "",
        APPROVAL_HEADING,
        "",
        "Nothing is exported until you approve this exact content. If every field above",
        "may be committed, run:",
        "",
        "```sh",
        f"anvil corpus add <run> --review <review folder> --corpus <corpus folder> "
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
            if index + count + 1 >= len(lines):
                raise bad()
            fence = lines[index]
            if not re.fullmatch(r"`{3,}", fence) or lines[index + count + 1] != fence:
                raise bad()
            value = "\n".join(lines[index + 1:index + 1 + count])
            index += count + 2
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
                secrets: re.Pattern[str], deny: DenyList, approver: str | None) -> tuple[str, dict[str, bytes]]:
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
        os.rename(staging, target)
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
