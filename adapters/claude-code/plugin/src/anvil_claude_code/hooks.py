"""Hook-time recording: append each hook payload to a private session buffer.

This runs inside Claude Code's hook process for every registered event. It
uses only the standard library, prints nothing, returns no decision and
swallows every error, so Claude Code's behavior never depends on it. At
``SessionEnd`` the buffer is handed to a detached uploader, so Claude Code
does not wait for Anvil either.

The one exception is ``/anvil-flag <reason>``. Its ``UserPromptSubmit`` hook
appends the flag to the buffer and blocks that prompt, so it never reaches
the model; the block reason tells the user whether the flag was recorded.
Every other prompt passes through untouched and is not recorded here (the
transcript holds it).

The buffer holds the raw hook payloads (the same data Claude Code writes to
its own transcript) in a ``0o700`` directory under ``CLAUDE_PLUGIN_DATA``, as ``0o600`` files, and is
deleted once the uploader has read it. Redaction happens in the uploader,
through the Anvil SDK, before anything is sent.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Mapping

from . import files

#: Built-in tools that edit files, and the input field naming the file.
FILE_TOOLS = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path",
              "NotebookEdit": "notebook_path"}
RECORDED = frozenset({"SessionStart", "PreToolUse", "PostToolUse", "PostToolUseFailure",
                      "SessionEnd"})
#: The record a new ``SessionStart`` appends to the buffer of a session that died.
ABANDONED = "SessionAbandoned"
#: The record ``/anvil-flag`` appends to the buffer.
FLAG = "AnvilFlag"
#: ``/anvil-flag`` and its plugin-namespaced form, then the reason.
_FLAG_COMMAND = re.compile(r"/(?:anvil-recorder:)?anvil-flag(?:\s+(.*))?", re.DOTALL)
#: Characters of a flag reason kept; a longer reason is cut and marked.
MAX_FLAG_REASON = 4000
FLAG_USAGE = "Usage: /anvil-flag <reason>; nothing was recorded."
CONFIG = ("ANVIL_URL", "ANVIL_API_KEY", "ANVIL_PROJECT_ID")
#: Seal sessions to this folder instead of, or as well as, uploading them.
RECORDER_DIR = "ANVIL_RECORDER_DIR"
MAX_PAYLOAD_BYTES = 16 * 1024 * 1024
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


class Unsafe(OSError):
    """The data directory exists but is not private to this user."""


def server_configured(env: Mapping[str, str]) -> bool:
    """Whether sessions are uploaded: all three Anvil server variables are set."""
    return all(env.get(name) for name in CONFIG)


def local_configured(env: Mapping[str, str]) -> bool:
    """Whether sessions are sealed to a local folder: ``ANVIL_RECORDER_DIR`` is set."""
    return bool(env.get(RECORDER_DIR))


def configured(env: Mapping[str, str]) -> bool:
    """Recording is on when a server or a local folder, and a plugin data directory, are configured."""
    return (server_configured(env) or local_configured(env)) and bool(env.get("CLAUDE_PLUGIN_DATA"))


def private_dir(path: Path) -> Path:
    """Create ``path`` as ``0o700``, or refuse one another user could read.

    An existing directory that is a symlink, someone else's, or open to group
    or others is refused rather than tightened, as the SDK spool does.
    """
    try:
        path.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        pass
    info = os.lstat(path)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) & 0o077):
        raise Unsafe("recorder directory is not private")
    return path


def data_dir(env: Mapping[str, str]) -> Path:
    """The recorder's private directory inside Claude Code's plugin data directory.

    Claude Code creates ``CLAUDE_PLUGIN_DATA`` readable by everyone (``0o755``),
    so the recorder keeps its files one level down, in a directory it owns.
    """
    return private_dir(Path(env["CLAUDE_PLUGIN_DATA"]) / "recorder")


def append(path: Path, record: Mapping[str, Any]) -> None:
    """Append one JSON line under an exclusive lock; parallel hooks share a buffer."""
    import fcntl

    line = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        os.write(descriptor, line)
    finally:
        os.close(descriptor)


def _file_target(payload: Mapping[str, Any]) -> str | None:
    field = FILE_TOOLS.get(payload.get("tool_name", ""))
    tool_input = payload.get("tool_input")
    if field and isinstance(tool_input, dict) and isinstance(tool_input.get(field), str):
        return tool_input[field]
    return None


def _transcript_size(path: Any) -> int:
    """Where this session's transcript entries start.

    A resumed session keeps its session ID and appends to the transcript of
    the session it resumes, so everything before this offset belongs to an
    earlier run. A new or forked session's transcript does not exist yet; a
    fork's is written later, starting with a copy of the history it forked.
    """
    if not isinstance(path, str):
        return 0
    try:
        return os.stat(path).st_size
    except FileNotFoundError:
        return 0


def record(payload: Mapping[str, Any], env: Mapping[str, str], entry: str) -> None:
    event = payload.get("hook_event_name")
    session = payload.get("session_id")
    if (event not in RECORDED or not isinstance(session, str)
            or not _SESSION_ID.fullmatch(session) or not configured(env)):
        return
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else os.getcwd()
    item: dict[str, Any] = {"hook": event, "recorded_at": time.time(), "payload": dict(payload)}
    if event == "SessionStart":
        item["tree"] = files.manifest(cwd)
        item["transcript_offset"] = _transcript_size(payload.get("transcript_path"))
    target = _file_target(payload)
    if target is not None:
        item["file"] = files.snapshot(target, cwd)
    sessions = private_dir(data_dir(env) / "sessions")
    buffer = sessions / f"{session}.jsonl"
    # Compaction fires SessionStart again inside the same, live session.
    if event == "SessionStart" and payload.get("source") != "compact" and os.path.lexists(buffer):
        abandon(buffer, item, env, entry)
    append(buffer, item)
    if event == "SessionEnd":
        handoff(buffer, env, entry)


def flag_reason(prompt: Any) -> str | None:
    """The reason of an ``/anvil-flag`` prompt, or None for any other prompt.

    One pair of matching quotes around the whole reason is dropped, so
    ``/anvil-flag "broke the migration"`` records ``broke the migration``.
    """
    if not isinstance(prompt, str):
        return None
    match = _FLAG_COMMAND.fullmatch(prompt.strip())
    if match is None:
        return None
    reason = (match.group(1) or "").strip()
    if len(reason) >= 2 and reason[0] == reason[-1] and reason[0] in "\"'":
        reason = reason[1:-1].strip()
    return reason


def prompt_submit(payload: Mapping[str, Any], env: Mapping[str, str]) -> dict[str, str] | None:
    """Record an ``/anvil-flag`` prompt and block it; let every other prompt through.

    The flag keeps its reason, the time and the transcript's size at that
    moment, which the uploader turns into its place in the conversation. The
    prompt is always blocked, recorded or not, so it never reaches the model.
    """
    reason = flag_reason(payload.get("prompt"))
    if reason is None:
        return None
    if not reason:
        return {"decision": "block", "reason": FLAG_USAGE}
    session = payload.get("session_id")
    if not configured(env):
        return {"decision": "block", "reason": "Anvil recorder is not configured, so nothing was recorded."}
    try:
        if not isinstance(session, str) or not _SESSION_ID.fullmatch(session):
            raise ValueError("no session to flag")
        flag: dict[str, Any] = {"reason": reason[:MAX_FLAG_REASON]}
        if len(reason) > MAX_FLAG_REASON:
            flag["reason_truncated"] = True
        sessions = private_dir(data_dir(env) / "sessions")
        append(sessions / f"{session}.jsonl", {
            "hook": FLAG, "recorded_at": time.time(), "flag": flag,
            "transcript_offset": _transcript_size(payload.get("transcript_path")),
            "payload": {"hook_event_name": FLAG, "session_id": session,
                        "transcript_path": payload.get("transcript_path")}})
    except Exception:
        return {"decision": "block", "reason": "Anvil could not record this flag, so nothing was recorded."}
    return {"decision": "block", "reason": "Anvil flag recorded: " + flag["reason"]}


def abandon(buffer: Path, start: Mapping[str, Any], env: Mapping[str, str], entry: str) -> None:
    """Hand off the buffer of a session that died before ``SessionEnd``.

    Resuming it starts a new session with the same ID, which would otherwise
    append to the dead one's buffer. The dead session is closed where the new
    one starts: its transcript ends at the new start's offset, and its end
    tree is the new start's tree. The uploader records the missing
    ``SessionEnd`` as a capture gap.
    """
    payload = start["payload"]
    append(buffer, {"hook": ABANDONED, "recorded_at": start["recorded_at"], "tree": start["tree"],
                    "transcript_end": start["transcript_offset"],
                    "payload": {"hook_event_name": ABANDONED, "session_id": payload.get("session_id"),
                                "transcript_path": payload.get("transcript_path")}})
    handoff(buffer, env, entry)


def handoff(buffer: Path, env: Mapping[str, str], entry: str) -> None:
    """Move the buffer aside and start the uploader without waiting for it.

    The rename means a resumed session starts a fresh buffer, and the
    uploader owns exactly the events of this one.
    """
    uploading = private_dir(data_dir(env) / "uploading")
    claimed = uploading / f"{buffer.stem}.{time.time_ns()}.jsonl"
    os.rename(buffer, claimed)
    subprocess.Popen(
        [sys.executable, entry, "--upload", str(claimed)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True,
    )


def main(argv: list[str]) -> int:
    try:
        if len(argv) == 3 and argv[1] == "--upload":
            from .upload import upload_buffer

            upload_buffer(Path(argv[2]), os.environ)
            return 0
        raw = sys.stdin.buffer.read(MAX_PAYLOAD_BYTES + 1)
        if len(raw) > MAX_PAYLOAD_BYTES:
            return 0
        payload = json.loads(raw)
        if isinstance(payload, dict) and payload.get("hook_event_name") == "UserPromptSubmit":
            reply = prompt_submit(payload, os.environ)
            if reply is not None:
                sys.stdout.write(json.dumps(reply))
        elif isinstance(payload, dict):
            record(payload, os.environ, argv[0])
    except BaseException:  # Recording must never change what Claude Code does.
        pass
    return 0
