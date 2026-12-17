"""Export a sealed recording as a ``claude plugin eval`` regression case (ANVIL-089).

``claude plugin eval`` runs a prompt in a sandboxed Claude Code and scores it
with graders. :func:`export_claude_eval` turns one recorded Claude Code
session into such a case: the recorded prompt, deterministic graders for the
recorded tool calls and file results, a fixed mock for every MCP tool the
session called (the recorded result, guarded by the recorded arguments), and a
scaffold script that restores the files the session's edit tools touched to
their recorded state before the session. Nothing recorded is executed and no
production MCP server is named: the case only holds recorded data.

The case format is what Claude Code :data:`SUPPORTED_CLAUDE_CODE` accepts (see
``docs/claude-plugin-eval.md``); it is not a versioned contract, so the export
records the CLI version it targets. The output depends only on the recording
and :data:`EXPORT_VERSION`: every file is written in a fixed order and form, with
no timestamp, so the same archive always yields the same bytes.

A recording the format cannot express faithfully is refused with a
:class:`ClaudeEvalError` naming why, never exported with a weaker check:
every recorded argument value is matched exactly (key order aside) by the
graders, and every file path exactly inside the case's working directory.
Messages hold no recorded payload.

The YAML is written by :func:`_yaml`, not a YAML library: Claude Code reads
YAML 1.2 and ends front matter at the next ``---`` anywhere, so every string
is quoted printable ASCII (escapes in double quotes for anything else), and
front matter escapes ``-``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .bundles import RecordingPolicyError, verify_importable_recording
from .canonical import CanonicalizationError, canonical_bytes, tool_schema_digest
from .mcp_fixtures import McpFixtureError, _declarations
from .replay.mcp import served_result

EXPORT_VERSION = "1"
#: The ``claude`` CLI version whose ``plugin eval`` case format this export was verified against.
SUPPORTED_CLAUDE_CODE = "2.1.351"
CASE_SCHEMA_VERSION = "1.0"
#: Built-in tools a case can reproduce inside its scaffold. Any other built-in
#: (Bash, Glob, WebFetch, ...) could reach past the scaffold or depends on
#: state the recording does not hold, so its recording is refused.
BUILTIN_TOOLS = ("Read", "Edit", "Write")
EDIT_TOOLS = ("Edit", "Write")
#: Tools the agent may call besides the recorded ones: ``ToolSearch`` loads
#: deferred MCP tool definitions and has no effect of its own.
META_TOOLS = ("ToolSearch",)
#: Gated tools ``claude plugin eval`` runs only when the operator grants them.
GATED_BUILTINS = ("Edit", "Write")
CASE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
#: Case directory names Claude Code does not run: ``results/`` holds reports and
#: ``mocks/`` mock responders.
RESERVED_CASE_NAMES = frozenset({"results", "mocks"})
#: Refusals caused by the operator's options rather than the recording: the
#: same recording exports with other options. The command exits 1 for these.
OPERATOR_INPUT_CODES = frozenset({"INVALID_CASE_NAME", "INVALID_TOOLS", "TOOL_UNDECLARED",
                                  "TOOL_SCHEMA_MISMATCH", "SERVER_NOT_RECORDED"})
_SEGMENT = re.compile(r"[A-Za-z0-9-]+(?:_[A-Za-z0-9-]+)*")
_PATH_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
_EXPECT_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}")
#: Keys a JavaScript path lookup does not read as plain own properties.
_EXPECT_UNSAFE = frozenset({"__proto__", "constructor", "prototype"})
_SAFE_BYTES = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 ,._:/=+-")
_JS_SPECIAL = frozenset("\\^$.*+?()[]{}|/")
_JSON_STRING_BODY = r'(?:[^"\\]|\\.)*'
_MAX_SAFE_INT = 2 ** 53 - 1
#: A trace line that starts an assistant message whose first block is a tool
#: call: Claude Code writes one trace line per content block.
_TOOL_USE_LINE = ('\\n\\{"type":"assistant","message":\\{(?:"' + _JSON_STRING_BODY + '":(?:"' + _JSON_STRING_BODY
                  + '"|null|true|false|-?[0-9][0-9.eE+-]*),)*"content":\\[\\{"type":"tool_use","id":"'
                  + _JSON_STRING_BODY + '","name":')
#: What ``String.prototype.trim`` removes besides what ``str.strip`` removes.
_JS_TRIMMED = frozenset("\ufeff")
_YAML_PLAIN_KEY = re.compile(r"[a-z_][a-z0-9_]*")
_YAML_WORDS = frozenset({"y", "n", "yes", "no", "on", "off", "true", "false", "null"})


class ClaudeEvalError(ValueError):
    """A recording cannot become an eval case. Messages hold no recorded payload."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class _Call:
    tool: str
    arguments: dict
    result: object
    change: dict | None
    schema_digest: str | None


def _refuse(code: str, message: str):
    raise ClaudeEvalError(code, message)


def _recorded_calls(events) -> tuple[str, list[_Call], dict]:
    """The one user prompt, the completed tool calls in recorded order, and the end checkpoint."""
    if len({event.stream_id for event in events}) > 1:
        _refuse("RECORDING_NOT_EXPORTABLE", "Recording has more than one stream")
    prompts, calls, requested, changes, end = [], [], {}, {}, None
    for event in sorted(events, key=lambda item: item.sequence):
        payload = event.payload
        if payload.get("redactions"):
            # A redacted value is not what the session saw or sent.
            _refuse("RECORDING_REDACTED", "Recording holds redacted values")
        invocation = str(event.invocation_id) if event.invocation_id else None
        if event.type == "message.created" and payload.get("role") == "user":
            prompts.append(payload.get("content"))
        elif event.type == "tool.requested":
            if invocation is None or invocation in requested:
                _refuse("RECORDING_NOT_EXPORTABLE", "A recorded tool call has no unique invocation")
            requested[invocation] = payload
        elif event.type == "tool.completed":
            request = requested.pop(invocation, None)
            if request is None or request.get("tool_name") != payload.get("tool_name"):
                _refuse("RECORDING_NOT_EXPORTABLE", "A recorded tool result has no request")
            calls.append((invocation, request, payload.get("result")))
        elif event.type == "tool.failed":
            _refuse("TOOL_FAILED", "A recorded tool call failed; a case cannot serve a failure")
        elif event.type == "state.checkpoint" and payload.get("label") == "claude_code.file_change":
            if invocation is None or invocation in changes:
                _refuse("RESTORE_INCOMPLETE", "A recorded file change has no unique tool call")
            changes[invocation] = payload.get("state")
        elif event.type == "state.checkpoint" and payload.get("label") == "claude_code.working_tree.end":
            end = payload.get("state")
    if requested:
        _refuse("RECORDING_NOT_EXPORTABLE", "A recorded tool call has no result")
    if len(prompts) != 1:
        # Later prompts would need the earlier conversation as history.
        _refuse("PROMPT_UNSUPPORTED", "Recording must hold exactly one user prompt")
    prompt = prompts[0]
    if isinstance(prompt, list) and all(isinstance(block, dict) and block.get("type") == "text"
                                        and isinstance(block.get("text"), str) for block in prompt):
        prompt = "".join(block["text"] for block in prompt)
    if not isinstance(prompt, str) or not prompt.strip():
        _refuse("PROMPT_UNSUPPORTED", "The recorded prompt is not text")
    result = []
    for invocation, request, recorded in calls:
        arguments = request.get("arguments")
        if type(request.get("tool_name")) is not str or type(arguments) is not dict:
            _refuse("RECORDING_NOT_EXPORTABLE", "A recorded tool call has no name or arguments")
        digest = request.get("arguments_schema_digest")
        result.append(_Call(request["tool_name"], arguments, recorded, changes.pop(invocation, None),
                            digest if type(digest) is str else None))
    if changes:
        _refuse("RESTORE_INCOMPLETE", "A recorded file change belongs to no tool call")
    if isinstance(end, dict) and end.get("unattributed_changes"):
        _refuse("RESTORE_INCOMPLETE", "The working tree changed in ways no recorded edit explains")
    return prompt, result, end


def _mcp_name(tool: str) -> tuple[str, str] | None:
    if not tool.startswith("mcp__"):
        return None
    server, separator, name = tool[len("mcp__"):].partition("__")
    if (not separator or _SEGMENT.fullmatch(server) is None or _SEGMENT.fullmatch(name) is None
            or len(server) > 64 or len(name) > 128):
        # ``__`` separates server and tool, so neither may hold it; a mock
        # directory or file is named after each.
        _refuse("UNSUPPORTED_TOOL", "An MCP tool name cannot name a mock")
    return server, name


def _relative(path: object) -> str:
    if (type(path) is not str or len(path) > 512
            or not all(_PATH_PART.fullmatch(part) for part in path.split("/"))):
        _refuse("RESTORE_UNSAFE_PATH", "A recorded file path cannot be restored inside the scaffold")
    return path


def _text(snapshot: object) -> bytes | None:
    """The bytes a snapshot restores, or None for an absent file. Refuse anything else."""
    if type(snapshot) is not dict:
        _refuse("RESTORE_INCOMPLETE", "A recorded file change has no snapshot")
    if snapshot.get("exists") is False:
        return None
    content = snapshot.get("content")
    if (snapshot.get("kind") != "file" or snapshot.get("outside_workspace") or type(content) is not str
            or hashlib.sha256(content.encode()).hexdigest() != snapshot.get("sha256")):
        _refuse("RESTORE_INCOMPLETE", "A recorded file cannot be restored byte for byte")
    return content.encode()


def _builtin_paths(calls: list[_Call]) -> tuple[list[tuple[str, bytes, int]], dict[str, bool], dict[int, str]]:
    """Scaffold files, the end existence of every file the session created, and each built-in call's relative path."""
    root = None
    for call in calls:
        if call.tool in EDIT_TOOLS:
            if type(call.change) is not dict or call.change.get("complete") is not True:
                _refuse("RESTORE_INCOMPLETE", "A recorded edit has no complete restore data")
            relative = _relative(call.change.get("path"))
            target = call.arguments.get("file_path")
            if type(target) is not str or not target.endswith("/" + relative):
                _refuse("RESTORE_INCOMPLETE", "A recorded edit's path does not match its restore data")
            base = target[:-len(relative) - 1]
            if root not in (None, base):
                _refuse("RESTORE_INCOMPLETE", "Recorded edits disagree on the working directory")
            root = base
        elif call.change is not None:
            _refuse("RESTORE_INCOMPLETE", "A recorded file change belongs to a tool that edits no file")
    # The scaffold puts back each edited file as its first recorded edit found it.
    scaffold, restored = [], set()
    for call in calls:
        if call.tool in EDIT_TOOLS and call.change["path"] not in restored:
            restored.add(call.change["path"])
            before = _text(call.change.get("before"))
            if before is not None:
                mode = call.change["before"].get("mode")
                scaffold.append((call.change["path"], before, mode & 0o777 if type(mode) is int else 0o644))
    # A file exists for a Read when the scaffold restores it or an earlier edit wrote it.
    readable = {path for path, _, _ in scaffold}
    restored_files = set(readable)
    final, relative_of = {}, {}
    for index, call in enumerate(calls):
        if call.tool not in BUILTIN_TOOLS:
            continue
        target = call.arguments.get("file_path")
        if root is None or type(target) is not str or not target.startswith(root + "/"):
            _refuse("RESTORE_INCOMPLETE", "A recorded built-in call reads a file the recording does not hold")
        relative = _relative(target[len(root) + 1:])
        relative_of[index] = relative
        if call.tool == "Read":
            if relative not in readable:
                _refuse("RESTORE_INCOMPLETE", "A recorded built-in call reads a file the recording does not hold")
            continue
        exists = _text(call.change.get("after")) is not None
        if relative not in restored_files:
            # The CLI's file_exists grader sees only files the run created.
            final[relative] = exists
        (readable.add if exists else readable.discard)(relative)
    paths = set(relative_of.values())
    if any(path.endswith("/" + other) for path in paths for other in paths):
        # A call's path is graded by its end, as the working directory is not known in advance.
        _refuse("AMBIGUOUS_PATHS", "One recorded file path ends with another, so graders could not tell them apart")
    return sorted(scaffold), dict(sorted(final.items())), relative_of


def _mock_body(result: object) -> str:
    try:
        served = served_result(result)
    except CanonicalizationError:
        _refuse("MCP_RESULT_UNSUPPORTED", "A recorded MCP result has no canonical form")
    blocks = served.get("content")
    if (served.get("isError") or len(blocks) != 1 or type(blocks[0]) is not dict
            or blocks[0].get("type") != "text" or type(blocks[0].get("text")) is not str):
        _refuse("MCP_RESULT_UNSUPPORTED", "A fixed mock serves exactly one text block")
    text = blocks[0]["text"]
    # The CLI trims a mock body as JavaScript trims, so surrounding whitespace
    # (by Python's or JavaScript's rules) cannot be served as recorded.
    if not text or text != text.strip() or text[0] in _JS_TRIMMED or text[-1] in _JS_TRIMMED or "\r" in text:
        _refuse("MCP_RESULT_UNSUPPORTED", "A recorded MCP result cannot be served byte for byte")
    # The CLI fills ``{{ input.<path> }}`` in a mock body from the call's input and
    # ``{{ file:<name> }}`` from a fixture, with no escape. Any ``{{`` is refused,
    # so no form the CLI templates now or later can alter the recorded text.
    if "{{" in text:
        _refuse("MCP_RESULT_UNSUPPORTED", "A recorded MCP result holds {{, which Claude Code would template")
    return text


def _expect(value: object) -> object:
    """The ``expect:`` guard for one recorded value: every scalar leaf, arrays as index maps."""
    if type(value) is dict or type(value) is list:
        items = value.items() if type(value) is dict else enumerate(value)
        guard = {}
        for key, item in items:
            # The CLI addresses nested values by dotted paths, so other keys cannot be stated.
            # The graders check such values exactly; the guard is an early abort.
            if type(value) is dict and (_EXPECT_KEY.fullmatch(key) is None or key in _EXPECT_UNSAFE):
                continue
            nested = _expect(item)
            if nested is not None:
                guard[str(key)] = nested
        return guard or None
    if type(value) is str or type(value) is bool or (type(value) is int and abs(value) <= _MAX_SAFE_INT):
        return value
    return None  # null and floats: the guard compares text, so the graders check these.


def _js_regex(text: str) -> str:
    return "".join("\\" + char if char in _JS_SPECIAL else char for char in text)


def _check_arguments(value: object) -> None:
    """Refuse a recorded value whose ``JSON.stringify`` text a case could not state exactly."""
    if type(value) is int and abs(value) > _MAX_SAFE_INT:
        # A JavaScript number cannot hold it, so the call's input is not the recorded value.
        _refuse("ARGUMENT_UNSUPPORTED", "A recorded argument holds an integer beyond 2^53 - 1")
    if type(value) is dict or type(value) is list:
        for item in (value.values() if type(value) is dict else value):
            _check_arguments(item)
    try:
        canonical_bytes(value)
    except CanonicalizationError:
        _refuse("ARGUMENT_UNSUPPORTED", "A recorded argument has no exact JSON form")


def _json_text(value: object) -> str:
    """``JSON.stringify`` of a value: RFC 8785 serializes scalars exactly as ECMAScript does."""
    return canonical_bytes(value).decode()


def _object_pattern(members: list[str]) -> str:
    """An object holding exactly these members, in any order.

    JSON text never repeats a key, so ``n`` members each matching one of ``n``
    patterns with distinct keys are those members.
    """
    if not members:
        return "\\{\\}"
    return "\\{(?:,?(?:" + "|".join(members) + ")){" + str(len(members)) + "}\\}"


def _value_pattern(value: object) -> str:
    """A regex matching exactly ``JSON.stringify`` of ``value``, object keys in any order."""
    if type(value) is dict:
        return _object_pattern([_js_regex(_json_text(key)) + ":" + _value_pattern(item)
                                for key, item in sorted(value.items())])
    if type(value) is list:
        return "\\[" + ",".join(_value_pattern(item) for item in value) + "\\]"
    return _js_regex(_json_text(value))


def _input_pattern(tool: str, arguments: dict, path: str | None) -> str:
    """A regex matching exactly the call's serialized input.

    ``path`` is a regex for a built-in call's ``file_path``: the case runs in
    its own working directory, so the recorded one cannot be stated.
    """
    members = []
    for key, value in sorted(arguments.items()):
        if key == "file_path" and path is not None:
            members.append('"file_path":"' + path + '"')
        else:
            members.append(_js_regex(_json_text(key)) + ":" + _value_pattern(value))
    exact = _object_pattern(members)
    if tool == "Edit" and "replace_all" not in arguments:
        # Claude Code adds Edit's default before the call is graded.
        return "(?:" + exact + "|" + _object_pattern(members + ['"replace_all":false']) + ")"
    return exact


def _input_match(tool: str, arguments: dict, relative: str | None) -> str:
    """``input_match`` for one recorded call: its exact input, ``file_path`` by its path in the working directory."""
    path = None if relative is None else _JSON_STRING_BODY + _js_regex("/" + relative)
    return "^" + _input_pattern(tool, arguments, path) + "$"


def _recorded_calls_pattern(calls: list[_Call], relative_of: dict[int, str]) -> str:
    """A trace regex for every recorded call, in recorded order, with its exact input.

    The trace's first line is the init event naming the working directory, so
    a built-in call's ``file_path`` is matched as exactly that directory and the
    recorded relative path. Each call is matched at its first occurrence after
    the previous one (a lookahead and a backreference make that choice final,
    which is correct for a subsequence and keeps matching linear). With the
    count graders and ``no-unrecorded-tools``, the run made these calls and no
    other: the files the session edited end as the recording left them.
    """
    pattern = '^\\{"type":"system","subtype":"init","cwd":"(' + _JSON_STRING_BODY + ')"'
    for group, (index, call) in enumerate(enumerate(calls), start=2):
        relative = relative_of.get(index)
        path = None if relative is None else "\\1" + _js_regex("/" + relative)
        line = (_TOOL_USE_LINE + _js_regex(_json_text(call.tool)) + ',"input":'
                + _input_pattern(call.tool, call.arguments, path))
        pattern += f"(?=([\\s\\S]*?{line}))\\{group}"
    return pattern


def _yaml_scalar(value: object, front_matter: bool) -> str:
    if value is None:
        return "null"
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    if type(value) is not str:
        raise TypeError("only JSON scalars are written")
    if all(0x20 <= ord(char) <= 0x7E for char in value) and not (front_matter and "-" in value):
        # Single quotes need no escapes besides '' for ', so a regex stays readable.
        return "'" + value.replace("'", "''") + "'"
    out = []
    for char in value:
        code = ord(char)
        if char in '"\\':
            out.append("\\" + char)
        elif char == "\n":
            out.append("\\n")
        elif char == "-" and front_matter:
            # Claude Code ends front matter at the next "---", even inside a string.
            out.append("\\x2d")
        elif 0x20 <= code <= 0x7E:
            out.append(char)
        elif code <= 0xFF:
            out.append(f"\\x{code:02x}")
        elif code <= 0xFFFF:
            out.append(f"\\u{code:04x}")
        else:
            out.append(f"\\U{code:08x}")
    return '"' + "".join(out) + '"'


def _yaml_key(key: str, front_matter: bool) -> str:
    if _YAML_PLAIN_KEY.fullmatch(key) and key not in _YAML_WORDS:
        return key
    return _yaml_scalar(key, front_matter)


def _yaml_lines(value: object, indent: int, front_matter: bool) -> list[str]:
    pad, lines = " " * indent, []
    if type(value) is dict:
        for key, item in value.items():
            name = _yaml_key(key, front_matter)
            if type(item) in (dict, list) and item:
                lines += [f"{pad}{name}:", *_yaml_lines(item, indent + 2, front_matter)]
            else:
                lines.append(f"{pad}{name}: {_yaml_inline(item, front_matter)}")
    else:
        for item in value:
            if type(item) in (dict, list) and item:
                nested = _yaml_lines(item, indent + 2, front_matter)
                lines += [f"{pad}- {nested[0][indent + 2:]}", *nested[1:]]
            else:
                lines.append(f"{pad}- {_yaml_inline(item, front_matter)}")
    return lines


def _yaml_inline(value: object, front_matter: bool) -> str:
    if type(value) is dict:
        return "{}"
    if type(value) is list:
        return "[]"
    return _yaml_scalar(value, front_matter)


def _yaml(document: dict, *, front_matter: bool = False) -> bytes:
    """Block YAML that YAML 1.1 and YAML 1.2 readers resolve alike.

    Every string is quoted: single-quoted when it is printable ASCII, else
    double-quoted printable ASCII with escapes (``\\u2028``, ``\\x85`` and
    ``\\ufeff`` included), so no reader sees a number, a boolean, a line break
    or a document marker where a string was recorded.
    Integers, booleans and null are written as JSON writes them, and keys are
    plain only when no reader could resolve them to anything but a string.
    """
    return ("\n".join(_yaml_lines(document, 0, front_matter)) + "\n").encode()


def _scaffold(files: list[tuple[str, bytes, int]], run_id: str) -> bytes:
    lines = ["#!/bin/sh",
             f"# Generated by anvil export claude-eval {EXPORT_VERSION} from run {run_id}.",
             "# Restores the files the recorded session edited to their state before it,",
             "# as relative paths in the case's working directory. It runs nothing else.",
             "set -eu", "umask 022"]
    for path, content, mode in files:
        if "/" in path:
            lines.append(f"mkdir -p '{path.rsplit('/', 1)[0]}'")
        escaped = "".join(chr(byte) if byte in _SAFE_BYTES else f"\\{byte:03o}" for byte in content)
        lines += [f"printf '{escaped}' > '{path}'", f"chmod {mode:o} '{path}'"]
    return ("\n".join(lines) + "\n").encode()


def _declared_tools(tools: Mapping[str, object], mcp: dict[str, dict[str, list[_McpCall]]]) -> dict[str, list]:
    declared = {}
    for server in sorted(tools):
        if server not in mcp:
            _refuse("SERVER_NOT_RECORDED", "Tool declarations were given for a server the recording never called")
        try:
            listed = _declarations(tools[server])
        except McpFixtureError as error:
            raise ClaudeEvalError(error.code, str(error)) from None
        by_name = {tool["name"]: tool for tool in listed}
        for name, calls in mcp[server].items():
            if name not in by_name:
                _refuse("TOOL_UNDECLARED", "A recorded tool of this server has no declaration")
            # A capture that records schema digests must have called this declaration.
            for call in calls:
                digest = call.arguments_schema_digest
                if digest is not None and digest != tool_schema_digest(by_name[name]["inputSchema"]):
                    _refuse("TOOL_SCHEMA_MISMATCH", "A recorded call used a different tool schema")
        declared[server] = [{key: tool[key] for key in ("name", "description", "inputSchema") if key in tool}
                            for tool in listed]
    return declared


@dataclass(frozen=True)
class _McpCall:
    arguments: dict
    body: str
    arguments_schema_digest: str | None


def export_claude_eval(archive: bytes, *, tools: Mapping[str, object] | None = None,
                       case_name: str = "recorded-session") -> dict[str, bytes]:
    """The files of a ``claude plugin eval`` eval directory for one recording, by relative path.

    ``archive`` is a recording archive as ``GET .../recordings/{id}/archive``
    returns it, verified as the verified-import route verifies one and
    accepted only when sealed complete with attested payloads. ``tools`` maps
    an MCP server name to its ``tools/list`` declarations (as
    :func:`anvil_server.mcp_fixtures.build_plan` takes them); a server given
    one gets ``mocks/<server>/_tools.json`` so the agent sees the real tool.
    """
    if type(case_name) is not str or CASE_NAME.fullmatch(case_name) is None or case_name in RESERVED_CASE_NAMES:
        _refuse("INVALID_CASE_NAME", "Expected a lowercase case name of letters, digits and hyphens, "
                                     "other than results and mocks")
    try:
        recording, events, _ = verify_importable_recording(archive)
    except RecordingPolicyError:
        _refuse("RECORDING_POLICY_REFUSED", "Recording holds values the server's redaction policy refuses")
    except ValueError:
        _refuse("RECORDING_INVALID", "Recording archive failed verification")
    manifest = recording["manifest"]
    if manifest.get("schema_version") != "2":
        _refuse("RECORDING_NOT_ATTESTED", "Recording does not attest event payloads")
    if manifest.get("capture_completeness") != "sealed_complete":
        _refuse("RECORDING_INCOMPLETE", "Recording is not sealed complete")
    prompt, calls, _ = _recorded_calls(events)

    mcp: dict[str, dict[str, list[_McpCall]]] = {}
    for call in calls:
        _check_arguments(call.arguments)
        named = _mcp_name(call.tool)
        if named is None:
            if call.tool not in BUILTIN_TOOLS:
                _refuse("UNSUPPORTED_TOOL", "Recording calls a built-in tool a case cannot confine to its scaffold")
            continue
        if call.change is not None:
            _refuse("RESTORE_INCOMPLETE", "A recorded file change belongs to an MCP tool")
        server, name = named
        mcp.setdefault(server, {}).setdefault(name, []).append(
            _McpCall(call.arguments, _mock_body(call.result), call.schema_digest))
    scaffold, final, relative_of = _builtin_paths(calls)
    for server, by_tool in mcp.items():
        for name, served in by_tool.items():
            # A fixed mock answers every call of its tool the same way.
            if len({(canonical_bytes(item.arguments), item.body) for item in served}) != 1:
                _refuse("MCP_CALLS_DIVERGE", "A recorded MCP tool was called with different arguments or results")
    declared = _declared_tools(tools or {}, mcp)

    run_id = recording["run_id"]
    files: dict[str, bytes] = {}
    for server in sorted(mcp):
        for name in sorted(mcp[server]):
            first = mcp[server][name][0]
            front = {"type": "fixed"}
            guard = _expect(first.arguments)
            if guard:
                front["expect"] = guard
            files[f"mocks/{server}/{name}.md"] = (b"---\n" + _yaml(front, front_matter=True) + b"---\n"
                                                  + first.body.encode() + b"\n")
        if server in declared:
            files[f"mocks/{server}/_tools.json"] = canonical_bytes({"tools": declared[server]})

    graders, distinct, counts, order = [], {}, {}, []
    for index, call in enumerate(calls):
        counts[call.tool] = counts.get(call.tool, 0) + 1
        if call.tool not in order:
            order.append(call.tool)
        key = (call.tool, canonical_bytes(call.arguments), relative_of.get(index))
        distinct.setdefault(key, [call, 0])[1] += 1
    for number, ((tool, _, relative), (call, times)) in enumerate(distinct.items(), start=1):
        graders.append({"type": "tool_used", "name": f"call-{number}-{tool}", "tool": tool,
                        "input_match": _input_match(tool, call.arguments, relative), "min": times, "max": times})
    for tool in order:
        graders.append({"type": "tool_used", "name": f"count-{tool}", "tool": tool,
                        "min": counts[tool], "max": counts[tool]})
    for number, (before, after) in enumerate(zip(order, order[1:]), start=1):
        graders.append({"type": "tool_order", "name": f"order-{number}", "before": before, "after": after})
    graders.append({"type": "regex", "name": "recorded-calls", "target": "trace",
                    "pattern": _recorded_calls_pattern(calls, relative_of), "match": "contains"})
    for path, exists in final.items():
        if exists:
            graders.append({"type": "file_exists", "name": f"file-{path}", "path": path, "exists": True})
    allowed = "|".join(_js_regex(tool) for tool in sorted(set(order) | set(META_TOOLS)))
    graders.append({"type": "regex", "name": "no-unrecorded-tools", "target": "trace",
                    "pattern": f'"type":"tool_use","id":"{_JSON_STRING_BODY}","name":"(?!(?:{allowed})")',
                    "match": "not_contains"})
    # The recording holds no failed call (it is refused otherwise), so any tool error is a regression.
    graders.append({"type": "regex", "name": "no-tool-errors", "target": "trace",
                    "pattern": '"is_error":true', "match": "not_contains"})

    case: dict = {"schema_version": CASE_SCHEMA_VERSION, "name": case_name, "runs": 1}
    if scaffold:
        case["context"] = {"scaffold_script": "scaffold.sh"}
        files[f"{case_name}/scaffold.sh"] = _scaffold(scaffold, run_id)
    case["execution"] = {"prompt": prompt, "max_turns": 2 * len(calls) + 4,
                         "allowed_tools": sorted(set(order))}
    case["graders"] = graders
    files[f"{case_name}/case.yaml"] = _yaml(case)
    grants = sorted(tool for tool in set(order) if tool in GATED_BUILTINS or tool.startswith("mcp__"))
    files[f"{case_name}/anvil-export.json"] = canonical_bytes({
        "export_version": EXPORT_VERSION, "claude_code": SUPPORTED_CLAUDE_CODE,
        "run_id": run_id, "recording_manifest_sha256": recording["manifest_sha256"],
        "allow_tools": grants, "scaffold": bool(scaffold)}) + b"\n"
    return dict(sorted(files.items()))


def write_export(files: Mapping[str, bytes], directory: Path) -> None:
    """Write an export into ``directory``, which must be missing or empty. Never overwrites."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    if any(directory.iterdir()):
        raise FileExistsError(f"{directory} is not empty")
    for relative, content in files.items():
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        mode = 0o755 if relative.endswith(".sh") else 0o644
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
