"""Turn one session buffer and its transcript into a sealed Anvil run.

The uploader runs detached, after Claude Code has moved on. It reads the
buffer the hooks wrote, deletes it, and builds the run in two steps:

1. ``plan`` is a pure function from hook records and transcript entries to
   event payloads, in conversation order. It never invents evidence: a tool
   call without hook evidence, or without a recorded outcome, becomes a
   ``capture.gap`` rather than a guessed event.
2. ``upload`` sends the plan through the Anvil capture SDK, whose redaction
   policy, extended with the plugin's credential patterns and named-credential
   rule (``redact``), scrubs every payload before it is buffered or sent, then
   asks the server to seal the run. In local mode (``ANVIL_RECORDER_DIR``)
   the SDK's transport is ``local.LocalStore`` instead, which seals the run
   with the server's own code and writes it to that folder; with both
   configured the session goes to each.

A run holds only what happened after its own ``SessionStart``. A resumed
session keeps its session ID and appends to the same transcript, so the
transcript is read from the byte offset that hook recorded. A forked session
gets a new ID and a new transcript, written after its ``SessionStart``, that
starts with a copy of the earlier conversation under the copied entries'
original timestamps; ``own_entries`` drops that copy. A session that died
before ``SessionEnd`` is closed by the next ``SessionStart`` with its ID
(``hooks.abandon``), and read only up to where that one starts.

An ``/anvil-flag`` record holds the transcript's size when the user flagged
the session. ``upload`` turns that into the number of this run's transcript
entries written before it, and ``plan`` emits the flag as a
``claude_code.flag`` checkpoint right after those entries' events.

When Anvil cannot be reached, or the session cannot be recorded faithfully,
a capture gap is appended to ``capture-gaps.jsonl`` in the plugin data
directory, and ``results/`` says what happened to the session. Neither file
holds payload content.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import urlencode, urlsplit

from . import ADAPTER, PLUGIN_VERSION, files, local, redact, version_support
from .hooks import (ABANDONED, FILE_TOOLS, FLAG, append, data_dir, local_configured, private_dir,
                    server_configured)

#: Payload fields opted into capture. The SDK scrubs credentials in all of them.
ALLOW = ("/input", "/content", "/arguments", "/result", "/state", "/label", "/detail")
#: Credential shapes beyond the SDK's built-in bearer, assignment and ``sk-``
#: patterns, so they are redacted before anything leaves this process. The
#: URL pattern takes the whole userinfo, with or without a user name.
PATTERNS = (
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
    r"\bgh[pousr]_[A-Za-z0-9]{16,}\b",
    r"\bgithub_pat_[A-Za-z0-9_]{20,}\b",
    r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b",
    r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)",
    r"(?<=://)[^/\s:@]{0,256}:[^/\s@]{1,256}(?=@)",
)
#: Whether the configured capture key is itself a redaction pattern. Only a
#: test turns this off, to show that the key would otherwise leak.
KEY_REDACTION = True
#: Fields of a file tool's result that hold a whole file, unbounded. The
#: call's before snapshot holds the same text, bounded.
UNBOUNDED_RESULT_FIELDS = ("originalFile",)
#: Local capture-gap records are the plugin's own format, not v1 capture gaps:
#: they have no run stream or sequence to point into.
LOCAL_GAP_FORMAT = "anvil-claude-code.local-gap.v1"
SEAL_TIMEOUT = 5.0
FLUSH_TIMEOUT = 30.0


class Unrecordable(Exception):
    """The session cannot be recorded faithfully. ``reason`` is a capture gap reason."""

    def __init__(self, reason: str, detail: str, run_id: str | None = None) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.run_id = run_id


def read_jsonl(path: Path, offset: int = 0, end: int | None = None,
               ends: list[int] | None = None) -> list[dict[str, Any]]:
    """JSON objects, one per line, from byte ``offset`` on, and before byte ``end``.

    An offset or end past the end of the file means it was replaced or
    truncated since they were taken, so it is read as unavailable. A line
    that runs past ``end`` was not complete there, and is left out. Given
    ``ends``, the byte offset where each returned object's line ends is
    appended to it.
    """
    entries = []
    with open(path, "rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        if offset > size or (end is not None and end > size):
            raise OSError("transcript is shorter than its recorded offset")
        handle.seek(offset)
        position = offset
        for line in handle:
            position += len(line)
            if end is not None and position > end:
                break
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                entries.append(item)
                if ends is not None:
                    ends.append(position)
    return entries


TOOL_HOOKS = ("PreToolUse", "PostToolUse", "PostToolUseFailure")


def _millis(stamp: Any) -> int | None:
    """A transcript timestamp (ISO 8601, UTC) in epoch milliseconds."""
    if not isinstance(stamp, str):
        return None
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return round(moment.timestamp() * 1000) if moment.tzinfo is not None else None


def own_entries(records: list[dict[str, Any]], entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The transcript from this session's first own conversation entry on.

    A forked session's transcript starts with a copy of the conversation it
    forked, under the copied entries' original timestamps, all earlier than
    this session's ``SessionStart``. That leading copy is dropped. The copy
    ends at the first entry stamped at or after ``SessionStart``, the first
    one without a timestamp, or the first that calls a tool this session's
    hooks saw, so a clock that went backwards cannot drop the session's own
    calls.
    """
    start = next((item for item in records if item["hook"] == "SessionStart"), None)
    began = start.get("recorded_at") if start else None
    if type(began) not in (int, float) or not math.isfinite(began):
        return entries
    cutoff = math.floor(began * 1000)
    hooked = {item["payload"].get("tool_use_id") for item in records if item["hook"] in TOOL_HOOKS}
    hooked.discard(None)
    for index, entry in enumerate(entries):
        message = entry.get("message")
        if entry.get("type") not in ("user", "assistant") or not isinstance(message, dict):
            continue
        stamp = _millis(entry.get("timestamp"))
        content = message.get("content")
        calls = {block.get("id") for block in content if isinstance(block, dict)
                 and block.get("type") == "tool_use"} if isinstance(content, list) else set()
        if stamp is None or stamp >= cutoff or calls & hooked:
            return entries[index:]
    return []


def _gap(detail: str, reason: str = "unknown") -> dict[str, Any]:
    return {"type": "capture.gap", "payload": {"reason": reason, "detail": detail}}


def _tool_steps(call: str, name: str, arguments: Any, hooks: Mapping[str, dict],
                result: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Events for one tool call, from its hook records and transcript result."""
    pre, post, failure = (hooks.get(kind) for kind in ("PreToolUse", "PostToolUse",
                                                       "PostToolUseFailure"))
    if pre is None and post is None and failure is None:
        return [_gap(f"{name} call has no hook evidence")]
    if pre is not None:
        arguments = pre["payload"].get("tool_input", arguments)
    steps = [{"type": "tool.requested", "call": call,
              "payload": {"tool_name": name, "arguments": arguments}}]
    if post is not None:
        result_value = post["payload"].get("tool_response")
        if name in FILE_TOOLS and isinstance(result_value, dict):
            result_value = {key: value for key, value in result_value.items()
                            if key not in UNBOUNDED_RESULT_FIELDS}
        completed = {"tool_name": name, "arguments": arguments, "result": result_value}
        duration = post["payload"].get("duration_ms")
        if type(duration) is int and duration >= 0:
            completed["duration_ms"] = duration
        steps.append({"type": "tool.completed", "call": call, "payload": completed})
    elif failure is not None or (result is not None and result.get("is_error") is True):
        # The SDK replaces the error with a fixed marker; the message is never kept.
        steps.append({"type": "tool.failed", "call": call, "payload": {
            "tool_name": name, "arguments": arguments,
            "error": {"type": "tool_error", "message": "tool call failed"}}})
    else:
        steps.append(_gap(f"{name} call has no recorded outcome"))
    if name in FILE_TOOLS:
        before = pre.get("file") if pre else None
        after = (post or failure or {}).get("file")
        if before is None or after is None:
            steps.append(_gap(f"{name} call is missing file restore data"))
        else:
            steps.append({"type": "state.checkpoint", "call": call, "payload": {
                "label": "claude_code.file_change",
                "state": {"tool_use_id": call, "tool_name": name, "path": after["path"],
                          "before": before, "after": after,
                          "complete": _restores(before) and _restores(after)}}})
    return steps


def _is_conversation(entry: Mapping[str, Any]) -> bool:
    return (entry.get("type") in ("user", "assistant") and not entry.get("isSidechain")
            and not entry.get("isMeta") and isinstance(entry.get("message"), dict))


def _conversation(entries: Iterable[dict[str, Any]]) -> Iterable[dict[str, Any]]:
    """Main-thread user and assistant transcript entries, in order."""
    return (entry for entry in entries if _is_conversation(entry))


def _flag_step(item: Mapping[str, Any], message_id: Any, tool_use_id: Any) -> dict[str, Any]:
    """A ``/anvil-flag`` record as a checkpoint: the reason, when, and what it follows."""
    state = dict(item.get("flag") or {})
    stamp = item.get("recorded_at")
    state["flagged_at"] = (datetime.fromtimestamp(stamp, timezone.utc).isoformat(timespec="milliseconds")
                           .replace("+00:00", "Z")
                           if type(stamp) in (int, float) and math.isfinite(stamp) else None)
    state["last_message_id"] = message_id
    state["last_tool_use_id"] = tool_use_id
    return {"type": "state.checkpoint", "payload": {"label": "claude_code.flag", "state": state}}


def place_flags(records: list[dict[str, Any]], entries: list[dict[str, Any]],
                ends: Mapping[int, int]) -> list[dict[str, Any]]:
    """Give each flag record the number of ``entries`` written before it.

    ``ends`` maps each entry (by ``id``) to the byte offset where its line
    ends; a flag follows every entry that ends at or before the transcript
    size it recorded. A flag without a usable size goes after them all.
    """
    placed = []
    for item in records:
        if item["hook"] == FLAG:
            offset = item.get("transcript_offset")
            position = (sum(1 for entry in entries if ends.get(id(entry), 0) <= offset)
                        if type(offset) is int else len(entries))
            item = {**item, "position": position}
        placed.append(item)
    return placed


def plan(records: list[dict[str, Any]], entries: list[dict[str, Any]],
         end_tree: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """Event payloads for one session, in conversation order. Pure."""
    calls: dict[str, dict[str, dict]] = {}
    order: list[str] = []
    subagent = False
    for item in records:
        call = item["payload"].get("tool_use_id")
        if item["hook"] in ("PreToolUse", "PostToolUse", "PostToolUseFailure") and isinstance(call, str):
            if item["payload"].get("agent_id") is not None:
                # A subagent's call: its conversation is a sidechain, which is not
                # recorded, so the call has no place on the main thread.
                subagent = True
                continue
            if call not in calls:
                order.append(call)
            calls.setdefault(call, {})[item["hook"]] = item
    results: dict[str, dict] = {}
    for entry in _conversation(entries):
        content = entry["message"].get("content")
        for block in content if isinstance(content, list) else ():
            if isinstance(block, dict) and block.get("type") == "tool_result":
                results[block.get("tool_use_id")] = block

    start = next((item for item in records if item["hook"] == "SessionStart"), None)
    steps: list[dict[str, Any]] = []
    if start is not None and "tree" in start:
        steps.append({"type": "state.checkpoint", "payload": {
            "label": "claude_code.working_tree.start", "state": start["tree"]}})
    else:
        steps.append(_gap("session start was not recorded"))
    seen: set[str] = set()
    # Flags in the order they were recorded, each emitted after the entries before it.
    flags = [item for item in records if item["hook"] == FLAG]
    last_message = last_call = None

    def flags_before(index: int) -> list[dict[str, Any]]:
        ready = [item for item in flags if item.get("position", len(entries)) <= index]
        for item in ready:
            flags.remove(item)
        return [_flag_step(item, last_message, last_call) for item in ready]

    for index, entry in enumerate(entries):
        steps += flags_before(index)
        if not _is_conversation(entry):
            continue
        message = entry["message"]
        content = message.get("content")
        if entry["type"] == "user":
            if isinstance(content, list):
                content = [block for block in content
                           if not (isinstance(block, dict) and block.get("type") == "tool_result")]
            if content:
                steps.append({"type": "message.created",
                              "payload": {"role": "user", "content": content}})
            continue
        for block in content if isinstance(content, list) else ():
            if isinstance(block, dict) and block.get("type") == "tool_use":
                call = block.get("id")
                seen.add(call)
                last_message, last_call = message.get("id"), call
                steps += _tool_steps(call, block.get("name") or "unknown", block.get("input"),
                                     calls.get(call, {}), results.get(call))
            elif isinstance(block, dict):
                last_message = message.get("id")
                steps.append({"type": "message.created", "payload": {"role": "assistant", "content": {
                    "message_id": message.get("id"), "model": message.get("model"),
                    "content": [block]}}})
    steps += flags_before(len(entries))
    for call in order:
        if call not in seen:
            hooks = calls[call]
            first = next(iter(hooks.values()))["payload"]
            steps += _tool_steps(call, first.get("tool_name") or "unknown",
                                 first.get("tool_input"), hooks, results.get(call))
    if subagent:
        steps.append(_gap("subagent tool calls are not recorded"))
    if any(item["hook"] == ABANDONED for item in records):
        steps.append(_gap("session ended without SessionEnd"))

    if start is not None and "tree" in start and end_tree is not None:
        steps.append({"type": "state.checkpoint", "payload": {
            "label": "claude_code.working_tree.end",
            "state": end_state(start["tree"], end_tree, steps,
                               start["payload"].get("cwd") or ".")}})
    return steps


def end_state(start: Mapping[str, Any], end: Mapping[str, Any], steps: list[dict[str, Any]],
              root: str) -> dict[str, Any]:
    """The end manifest, and the files no recorded edit explains.

    A Bash command that writes a file leaves no per-call restore data, so
    each such change carries its expected digest and its end snapshot. A
    file an edit tool touched is expected in the state its last edit left;
    anything else changed it afterwards. ``complete`` is false when the
    manifests are partial or an end snapshot cannot restore the end
    manifest's file (its text is omitted, or it changed again since).
    """
    expected: dict[str, dict[str, Any] | None] = dict(files.by_path(start))
    for step in steps:
        if (step["type"] == "state.checkpoint"
                and step["payload"]["label"] == "claude_code.file_change"):
            state = step["payload"]["state"]
            expected[state["path"]] = _manifest_entry(state["after"])
    after = files.by_path(end)
    complete = bool(end.get("complete", False) and start.get("complete", False))
    unattributed = []
    for path in sorted(set(expected) | set(after)):
        if expected.get(path) == after.get(path):
            continue
        if path in after:
            snapshot = files.snapshot(path, root)
            if "content" not in snapshot or snapshot.get("sha256") != after[path]["sha256"]:
                complete = False
        else:
            snapshot = {"path": path, "exists": False}
        unattributed.append({"path": path, "before": expected.get(path), "after": snapshot})
    return {"files": end.get("files", []), "complete": complete,
            "unattributed_changes": unattributed}


def _restores(snapshot: Mapping[str, Any]) -> bool:
    """Whether a snapshot alone can put its file back: absent, a link, or its whole text."""
    return (snapshot.get("exists") is False or snapshot.get("kind") == "symlink"
            or (snapshot.get("kind") == "file" and "content" in snapshot))


def _manifest_entry(snapshot: Mapping[str, Any]) -> dict[str, Any] | None:
    """A snapshot as a manifest lists it: regular files in the workspace only."""
    if (snapshot.get("exists") and snapshot.get("kind") == "file"
            and not snapshot.get("outside_workspace")):
        return {"sha256": snapshot["sha256"], "size": snapshot["size"]}
    return None


def _policy(api_key: str | None):
    """The SDK policy plus the plugin's patterns, the capture key and named credentials."""
    from anvil import RedactionPolicy

    class Policy(RedactionPolicy):
        def apply(self, event_type, payload):
            # The named rule runs first as well as last: the SDK's assignment
            # pattern would otherwise take a name with its value (``password: |``)
            # and leave what follows, such as a YAML block, for nobody to find.
            early: set[str] = set()
            named = {field: value if field in ("redactions", "replay_safe")
                     else redact.scrub(value, "/" + field, early)
                     for field, value in payload.items()}
            result = super().apply(event_type, named)
            found = set(result["redactions"]) | {path for path in early if _resolves(result, path)}
            for field in [f for f in result if f not in ("redactions", "replay_safe")]:
                result[field] = redact.scrub(result[field], "/" + field, found)
            if found != set(result["redactions"]):
                result["redactions"] = sorted(found)
                result["replay_safe"] = False
            if isinstance(result.get("state"), dict) and "complete" in result["state"] and (
                    any(path == "/state" or path.startswith("/state/") for path in found)
                    or _paths(result["state"]) != _paths(payload.get("state"))):
                # Redacted content no longer restores its file byte for byte. A
                # redacted path no longer says where its file goes, and two
                # files can collapse to one name. Either way the checkpoint
                # cannot restore what it describes.
                result["state"]["complete"] = False
            return result

    # The capture key is in Claude Code's environment, so a tool can print it.
    key = (re.escape(api_key),) if KEY_REDACTION and api_key else ()
    return Policy(allow=ALLOW, patterns=(*PATTERNS, *key))


def _resolves(document: Any, pointer: str) -> bool:
    """Whether a JSON pointer names a value in ``document``."""
    for token in pointer.split("/")[1:]:
        key = token.replace("~1", "/").replace("~0", "~")
        if isinstance(document, dict) and key in document:
            document = document[key]
        elif isinstance(document, list) and key.isdigit() and int(key) < len(document):
            document = document[int(key)]
        else:
            return False
    return True


def _paths(state: Any) -> list[Any] | None:
    """The file paths a working-tree checkpoint restores to, or None for any other state."""
    if not isinstance(state, dict) or "complete" not in state:
        return None
    entries = [*(state.get("files") or ()), *(state.get("unattributed_changes") or ())]
    return [entry.get("path") if isinstance(entry, dict) else entry for entry in entries]


def _seal(base_url: str, api_key: str, project_id: str, run_id: str, incomplete: bool) -> bool:
    from anvil import HTTPTransport

    HTTPTransport(base_url, api_key)  # The same endpoint rules as capture: HTTPS except loopback.
    parsed = urlsplit(base_url)
    connection_type = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    connection = connection_type(parsed.hostname, parsed.port, timeout=SEAL_TIMEOUT)
    query = urlencode({"project_id": project_id,
                       "acknowledge_incomplete": "true" if incomplete else "false"})
    try:
        connection.request("POST", f"/v1/runs/{run_id}:seal?{query}", headers={
            "Authorization": "Bearer " + api_key, "Idempotency-Key": secrets.token_hex(16)})
        return connection.getresponse().status == 202
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def prepare(records: list[dict[str, Any]]) -> dict[str, Any]:
    """The session's planned events and run input, once for every destination."""
    payloads = [item["payload"] for item in records]
    transcript = next((p["transcript_path"] for p in payloads
                       if isinstance(p.get("transcript_path"), str)), None)
    starts = [item for item in records if item["hook"] == "SessionStart"
              and item["payload"].get("source") != "compact"]
    if len(starts) > 1:
        # Two sessions in one buffer cannot be told apart reliably.
        raise Unrecordable("unknown", "session buffer holds more than one session")
    start = starts[0] if starts else None
    # A resumed session appends to the transcript it resumed: only what was
    # written after this session's start belongs to this run. A session that
    # died is read up to where the session that closed it started.
    offset = start.get("transcript_offset") if start else None
    abandoned = next((item for item in records if item["hook"] == ABANDONED), None)
    stop = abandoned.get("transcript_end") if abandoned else None
    if not (type(stop) is int and stop >= 0 and abandoned["payload"].get("transcript_path") == transcript):
        stop = None
    ends: list[int] = []
    try:
        entries = read_jsonl(Path(transcript), offset if type(offset) is int and offset > 0 else 0,
                             stop, ends) if transcript else []
    except OSError:
        entries = []
    line_ends = {id(entry): end for entry, end in zip(entries, ends)}
    entries = own_entries(records, entries)
    records = place_flags(records, entries, line_ends)
    if not entries:
        raise Unrecordable("unknown", "session transcript is unavailable")
    version = next((e["version"] for e in entries if isinstance(e.get("version"), str)), None)
    support = version_support(version)
    if support == "unsupported":
        raise Unrecordable("unknown", "unsupported Claude Code version")
    cwd = start["payload"].get("cwd") if start else None
    if abandoned is not None:
        end_tree = abandoned.get("tree") if isinstance(abandoned.get("tree"), dict) else None
    else:
        end_tree = files.manifest(cwd) if isinstance(cwd, str) else None
    steps = plan(records, entries, end_tree)
    if support == "unverified":
        # Recorded as a verified version would be, but nobody checked that its
        # hooks and transcript still mean what the plan assumes: say so first.
        steps.insert(0, _gap(f"Claude Code {version} is not a verified version: its hook and "
                             "transcript formats are unverified"))
    gaps = sum(step["type"] == "capture.gap" for step in steps)
    session = payloads[0].get("session_id")
    end = next((p for p in reversed(payloads) if p.get("hook_event_name") == "SessionEnd"), {})
    # Tool hooks carry the model; a session without tool calls has it only in its replies.
    model = next((p["model"] for p in payloads if isinstance(p.get("model"), str)), None) or next(
        (e["message"]["model"] for e in _conversation(entries)
         if e["type"] == "assistant" and isinstance(e["message"].get("model"), str)), None)
    return {"steps": steps, "gaps": gaps, "session": session, "input": {
        "session_id": session, "claude_code_version": version, "model": model,
        "source": start["payload"].get("source") if start else None,
        "end_reason": end.get("reason")}}


def capture(client, prepared: Mapping[str, Any], refused: str) -> tuple[str | None, int, int]:
    """Emit the planned events through ``client``: the run ID, events emitted and gaps.

    ``refused`` is the capture gap's detail when the destination does not
    accept the run at all.
    """
    from anvil import CaptureError

    run_id = None
    gaps = prepared["gaps"]
    try:
        run = client.run("claude-code", adapter=ADAPTER, adapter_version=PLUGIN_VERSION,
                         input=prepared["input"])
        with run:
            run_id = run.run_id
            emitted = 1  # run.started
            invocations: dict[str, Any] = {}
            for step in prepared["steps"]:
                payload = dict(step["payload"])
                if step["type"] == "capture.gap":
                    payload["after_sequence"] = emitted - 1
                invocation = None
                if step.get("call") is not None:
                    invocation = invocations.get(step["call"]) or run.invocation()
                    invocations[step["call"]] = invocation
                # Hook capture cannot prove a built-in tool had no other effect,
                # so nothing it records claims replay eligibility.
                try:
                    run.emit(step["type"], payload | {"replay_safe": False}, invocation=invocation)
                except (CaptureError, ValueError):
                    # The event schema or the redaction policy refused this payload
                    # (a non-finite number, say). Record the loss in place, so the run
                    # still ends and seals, as incomplete.
                    run.emit("capture.gap", {
                        "reason": "unknown", "after_sequence": emitted - 1, "replay_safe": False,
                        "detail": f"a {step['type']} event could not be recorded"})
                    gaps += 1
                emitted += 1
    except CaptureError:
        raise Unrecordable("exporter_failure", refused, run_id) from None
    finally:
        try:
            client.close(FLUSH_TIMEOUT)
        except CaptureError:
            pass  # Loss is read from the client's status.
    return run_id, emitted, gaps


def send(prepared: Mapping[str, Any], env: Mapping[str, str], policy) -> dict[str, Any]:
    """Record the session as a run on the Anvil server and request its seal."""
    from anvil import AnvilClient

    url, key, project = env["ANVIL_URL"], env["ANVIL_API_KEY"], env["ANVIL_PROJECT_ID"]
    client = AnvilClient(url, key, project_id=project, redaction=policy)
    run_id, emitted, gaps = capture(client, prepared, "Anvil did not accept the session")
    lost = client.status.incomplete
    incomplete = bool(gaps) or lost
    if not _seal(url, key, project, run_id, incomplete):
        raise Unrecordable("exporter_failure", "Anvil did not accept the seal request", run_id)
    return {"run_id": run_id, "state": "seal_requested", "events": emitted + 1,
            "acknowledged_incomplete": incomplete, "gaps": gaps, "lost_events": lost}


def seal_locally(prepared: Mapping[str, Any], env: Mapping[str, str], policy) -> dict[str, Any]:
    """Seal the session as a run in ``ANVIL_RECORDER_DIR``, as the server would seal it.

    Nothing is sent anywhere: the SDK's transport is ``local.LocalStore``.
    """
    from anvil import AnvilClient

    try:
        directory = local.recorder_dir(env)
        project = local.project_id(env)
    except ValueError:
        raise Unrecordable("unknown", "the local recorder is misconfigured") from None
    try:
        private_dir(directory)  # Refuse a folder others can read before capturing anything.
    except OSError:
        raise Unrecordable("unknown", "the local recorder folder is not private") from None
    store = local.LocalStore(project)
    client = AnvilClient(project_id=project, transport=store, redaction=policy)
    run_id, emitted, gaps = capture(client, prepared, "the session could not be sealed locally")
    lost = client.status.incomplete
    incomplete = bool(gaps) or lost
    try:
        manifest, archive = store.seal(run_id, incomplete)
        path = local.write_run(directory, run_id, archive)
    except (local.SealRefused, OSError, ValueError):
        raise Unrecordable("exporter_failure", "the session could not be sealed locally", run_id) from None
    return {"run_id": run_id, "state": "sealed", "path": str(path),
            "capture_completeness": manifest["capture_completeness"], "events": emitted + 1,
            "acknowledged_incomplete": incomplete, "gaps": gaps, "lost_events": lost}


def upload(records: list[dict[str, Any]], env: Mapping[str, str]) -> dict[str, Any]:
    """Record one session: sealed locally, uploaded to Anvil, or both.

    With only ``ANVIL_RECORDER_DIR`` the result is the local run's. With only
    the server variables it is the server run's. With both, the session is
    recorded to each, with the same plan and redaction policy, and the result
    is the server run's with the local run's under ``local``; one failing
    does not stop the other.
    """
    prepared = prepare(records)
    # The capture key is in Claude Code's environment, so a tool can print it:
    # redact it in every destination, so both record the same payloads.
    policy = _policy(env.get("ANVIL_API_KEY") or None)
    targets = [(name, record) for name, record, on in (
        ("local", seal_locally, local_configured(env)), ("server", send, server_configured(env))) if on]
    if not targets:
        raise Unrecordable("unknown", "no recorder destination is configured")
    if len(targets) == 1:
        return targets[0][1](prepared, env, policy)
    results: dict[str, dict[str, Any]] = {}
    for name, record in targets:
        # Each destination fails on its own: any error in one, expected or not,
        # becomes that destination's gap, and the other still runs and keeps
        # its result.
        try:
            results[name] = record(prepared, env, policy)
        except Unrecordable as failure:
            failed = (failure.reason, failure.detail, failure.run_id)
        except Exception:
            failed = ("sdk_crash", CRASHED[name], None)
        else:
            continue
        reason, detail, run_id = failed
        results[name] = {"run_id": run_id, "state": "capture_gap", "capture_gap": local_gap(
            data_dir(env), prepared["session"], reason, detail, run_id)}
    return {**results["server"], "local": results["local"]}


#: The gap detail for an unexpected error in one destination when both are configured.
CRASHED = {"local": "sealing the session locally failed", "server": "the upload to Anvil failed"}


def local_gap(data: Path, session: str | None, reason: str, detail: str,
              run_id: str | None = None) -> dict[str, Any]:
    """Record evidence Anvil never received, where the user can find it."""
    gap = {"format": LOCAL_GAP_FORMAT, "session_id": session, "run_id": run_id, "reason": reason,
           "detail": detail, "detected_by": "sdk",
           "detected_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds")
           .replace("+00:00", "Z")}
    append(data / "capture-gaps.jsonl", gap)
    return gap


def upload_buffer(buffer: Path, env: Mapping[str, str]) -> dict[str, Any]:
    """Upload one claimed buffer, delete it, and write the session's result."""
    data = data_dir(env)
    uploading = private_dir(data / "uploading")
    if buffer.parent.resolve() != uploading.resolve() or buffer.is_symlink():
        raise ValueError("buffer is not a claimed session buffer")
    try:
        records = [item for item in read_jsonl(buffer)
                   if isinstance(item.get("payload"), dict) and isinstance(item.get("hook"), str)]
    finally:
        buffer.unlink(missing_ok=True)
    session = records[0]["payload"].get("session_id") if records else None
    try:
        if not records:
            raise Unrecordable("unknown", "session buffer is empty")
        result = upload(records, env)
        for part in (result, result.get("local")):
            if part is not None and part.get("lost_events"):
                part["capture_gap"] = local_gap(
                    data, session, "exporter_failure",
                    "some events were not sealed locally" if part["state"] == "sealed"
                    else "some events did not reach Anvil", part["run_id"])
    except Unrecordable as failure:
        result = {"run_id": failure.run_id, "state": "capture_gap", "capture_gap": local_gap(
            data, session, failure.reason, failure.detail, failure.run_id)}
    except Exception:
        result = {"run_id": None, "state": "capture_gap",
                  "capture_gap": local_gap(data, session, "sdk_crash", "the uploader failed")}
    result["session_id"] = session
    results = private_dir(data / "results")
    temporary = results / f".{buffer.stem}.tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(result, handle)
    os.rename(temporary, results / f"{buffer.stem}.json")
    return result
