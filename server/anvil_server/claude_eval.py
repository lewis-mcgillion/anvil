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
:class:`ClaudeEvalError` naming why, never exported with a weaker check.
Messages hold no recorded payload.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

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
_SEGMENT = re.compile(r"[A-Za-z0-9-]+(?:_[A-Za-z0-9-]+)*")
_PATH_PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
_EXPECT_KEY = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SAFE_BYTES = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789 ,._:/=+-")
_JS_SPECIAL = frozenset("\\^$.*+?()[]{}|/")
_JSON_STRING_BODY = r'(?:[^"\\]|\\.)*'
_MAX_SAFE_INT = 2 ** 53 - 1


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
    # The CLI trims a mock body, so surrounding whitespace cannot be served as recorded.
    if not text or text != text.strip() or "\r" in text:
        _refuse("MCP_RESULT_UNSUPPORTED", "A recorded MCP result cannot be served byte for byte")
    return text


def _expect(value: object) -> object:
    """The ``expect:`` guard for one recorded value: every scalar leaf, arrays as index maps."""
    if type(value) is dict or type(value) is list:
        items = value.items() if type(value) is dict else enumerate(value)
        guard = {}
        for key, item in items:
            # The CLI addresses nested values by dotted paths, so other keys cannot be stated.
            if type(value) is dict and _EXPECT_KEY.fullmatch(key) is None:
                continue
            nested = _expect(item)
            if nested is not None:
                guard[str(key)] = nested
        return guard or None
    if type(value) is str or type(value) is bool or (type(value) is int and abs(value) <= _MAX_SAFE_INT):
        return value
    return None  # null and floats: the CLI's guard cannot state them; the graders do.


def _js_regex(text: str) -> str:
    return "".join("\\" + char if char in _JS_SPECIAL else char for char in text)


def _json_text(value: object) -> str:
    """``JSON.stringify`` of a scalar the way the CLI serializes a tool input."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _member_pattern(key: str, value: object, relative: str | None) -> str | None:
    name = _js_regex(_json_text(key)) + ":"
    if key == "file_path" and relative is not None:
        # The case runs in its own working directory, so only the path inside it is fixed.
        return name + '"' + _JSON_STRING_BODY + _js_regex("/" + _json_text(relative)[1:])
    if (type(value) in (str, bool) or value is None
            or (type(value) is int and abs(value) <= _MAX_SAFE_INT)):
        return name + _js_regex(_json_text(value))
    return None


def _input_match(arguments: dict, relative: str | None) -> str:
    """A regex matching the call's serialized input whatever its key order: one lookahead per scalar member."""
    members = [_member_pattern(key, value, relative) for key, value in sorted(arguments.items())]
    return "^" + "".join(f"(?=[\\s\\S]*[{{,]{member}[,}}])" for member in members if member)


def _keys(value: object) -> set[str]:
    if type(value) is dict:
        return set(value).union(*(_keys(item) for item in value.values()))
    if type(value) is list:
        return set().union(*(_keys(item) for item in value))
    return set()


def _unknown_keys(arguments: dict) -> str:
    """A regex matching any object key, at any depth, the recorded arguments never used.

    A ``"`` inside a JSON string is always escaped, so ``[{,]"...":`` matches keys only.
    """
    known = "|".join(_js_regex(_json_text(key)[1:-1]) for key in sorted(_keys(arguments)))
    return f'[{{,]"(?!(?:{known})":){_JSON_STRING_BODY}":' if known else f'[{{,]"{_JSON_STRING_BODY}":'


def _yaml(document: object) -> bytes:
    return yaml.safe_dump(document, sort_keys=False, allow_unicode=True, default_flow_style=False,
                          width=2 ** 31 - 1).encode()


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
    if type(case_name) is not str or CASE_NAME.fullmatch(case_name) is None:
        _refuse("INVALID_CASE_NAME", "Expected a lowercase case name of letters, digits and hyphens")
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
        try:
            canonical_bytes(call.arguments)
        except CanonicalizationError:
            _refuse("RECORDING_NOT_EXPORTABLE", "Recorded arguments have no canonical form")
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
            files[f"mocks/{server}/{name}.md"] = b"---\n" + _yaml(front) + b"---\n" + first.body.encode() + b"\n"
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
                        "input_match": _input_match(call.arguments, relative), "min": times, "max": times})
    for tool in order:
        graders.append({"type": "tool_used", "name": f"count-{tool}", "tool": tool,
                        "min": counts[tool], "max": counts[tool]})
        if _mcp_name(tool) is not None:
            recorded = mcp[_mcp_name(tool)[0]][_mcp_name(tool)[1]][0].arguments
            graders.append({"type": "tool_used", "name": f"no-unrecorded-arguments-{tool}", "tool": tool,
                            "input_match": _unknown_keys(recorded), "min": 0, "max": 0})
    for number, (before, after) in enumerate(zip(order, order[1:]), start=1):
        graders.append({"type": "tool_order", "name": f"order-{number}", "before": before, "after": after})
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
