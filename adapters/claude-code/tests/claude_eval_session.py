"""A recorded Claude Code session for ``anvil export claude-eval`` (ANVIL-089).

The session is recorded by the recorder's own hook code and uploader into
``local_anvil.LocalAnvil``, as ``test_recorder.py`` does, so its events,
file snapshots and seal are the ones a real session produces. It calls one
MCP tool and the built-in ``Read``, ``Edit`` and ``Write`` tools in a working
tree holding ``notes.txt``.

``python adapters/claude-code/tests/claude_eval_session.py OUT`` writes the
sealed recording archive to ``OUT``. ``server/tests/claude_eval/recording.anvil``
was written this way and is the pinned recording of the golden-file tests.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path

TESTS = Path(__file__).resolve().parent
PACKAGE = TESTS.parent
REPO = PACKAGE.parents[1]
for _path in (PACKAGE / "plugin" / "src", REPO / "server", REPO / "sdk" / "python", TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from anvil_claude_code import SUPPORTED_CLAUDE_CODE, hooks  # noqa: E402
from anvil_claude_code.upload import upload_buffer  # noqa: E402
from anvil_server.bundles import export_bundle  # noqa: E402
from anvil_server.identifiers import new_uuid7  # noqa: E402
from local_anvil import PROJECT, LocalAnvil  # noqa: E402

HOOK = PACKAGE / "plugin" / "hooks" / "anvil_hook.py"
SESSION = "5f0c7a52-3a1e-4d2a-9d6e-000000000347"
KEY = "anvil-eval-capture-key-0347"
PROMPT = "Check stock for SKU A, then update notes.txt and write summary.txt."
START_NOTES = "hello\n"
LOOKUP_RESULT = [{"type": "text", "text": '{"available": true, "sku": "A"}'}]
FINAL_TEXT = "Updated notes.txt and wrote summary.txt."


def steps(work: Path, lookup: dict | None = None) -> list[tuple[str, dict]]:
    """The recorded tool calls, in order, with paths in ``work``; ``lookup`` replaces the MCP call's arguments."""
    notes, summary = str(work / "notes.txt"), str(work / "summary.txt")
    return [
        ("mcp__inventory__lookup", {"sku": "A"} if lookup is None else lookup),
        ("Read", {"file_path": notes}),
        ("Edit", {"file_path": notes, "old_string": "hello", "new_string": "hello world"}),
        ("Write", {"file_path": summary, "content": "SKU A is available\n"}),
    ]


def _apply(name: str, arguments: dict, result: list[dict]) -> object:
    """Do what the built-in tool did to the working tree and return its response."""
    path = Path(arguments.get("file_path", ""))
    if name == "Read":
        return {"type": "text", "file": {"filePath": str(path), "content": path.read_text()}}
    if name == "Edit":
        path.write_text(path.read_text().replace(arguments["old_string"], arguments["new_string"], 1))
        return {"filePath": str(path), "oldString": arguments["old_string"],
                "newString": arguments["new_string"]}
    if name == "Write":
        existed = path.exists()
        path.write_text(arguments["content"])
        return {"type": "update" if existed else "create", "filePath": str(path)}
    return result


def record(root: Path, lookup: dict | None = None, result: list[dict] | None = None,
           plan: Callable[[Path], list[tuple[str, dict]]] | None = None) -> bytes:
    """Record the session under ``root`` and return its sealed recording archive.

    ``lookup`` and ``result`` replace the MCP call's recorded arguments and result.
    ``plan`` maps the working directory to the tool calls to make instead of
    :func:`steps` (the example in ``examples/claude-code-regression`` records a
    session that skips the MCP call this way).
    """
    work, data = root / "work", root / "plugin-data"
    work.mkdir(parents=True)
    data.mkdir()
    (work / "notes.txt").write_text(START_NOTES)
    (work / "README.md").write_text("scratch project\n")
    transcript = root / "transcript.jsonl"
    calls = steps(work, lookup) if plan is None else plan(work)
    entries = [{"type": "user", "version": SUPPORTED_CLAUDE_CODE, "sessionId": SESSION,
                "message": {"role": "user", "content": PROMPT}}]
    for index, (name, arguments) in enumerate(calls, start=1):
        entries.append({"type": "assistant", "version": SUPPORTED_CLAUDE_CODE, "sessionId": SESSION,
                        "message": {"id": f"msg_{index}", "model": "claude-sonnet-4-5", "role": "assistant",
                                    "content": [{"type": "tool_use", "id": f"toolu_{index}",
                                                 "name": name, "input": arguments}]}})
        entries.append({"type": "user", "version": SUPPORTED_CLAUDE_CODE, "sessionId": SESSION,
                        "message": {"role": "user", "content": [
                            {"type": "tool_result", "tool_use_id": f"toolu_{index}", "content": "ok",
                             "is_error": False}]}})
    entries.append({"type": "assistant", "version": SUPPORTED_CLAUDE_CODE, "sessionId": SESSION,
                    "message": {"id": "msg_final", "model": "claude-sonnet-4-5", "role": "assistant",
                                "content": [{"type": "text", "text": FINAL_TEXT}]}})

    with LocalAnvil(KEY) as anvil:
        env = {"ANVIL_URL": anvil.url, "ANVIL_API_KEY": KEY, "ANVIL_PROJECT_ID": PROJECT,
               "CLAUDE_PLUGIN_DATA": str(data)}

        def hook(event: str, **fields) -> None:
            hooks.record({"session_id": SESSION, "transcript_path": str(transcript), "cwd": str(work),
                          "hook_event_name": event, **fields}, env, str(HOOK))

        hook("SessionStart", source="startup")
        transcript.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
        for index, (name, arguments) in enumerate(calls, start=1):
            hook("PreToolUse", tool_name=name, tool_input=arguments, tool_use_id=f"toolu_{index}")
            response = _apply(name, arguments, LOOKUP_RESULT if result is None else result)
            hook("PostToolUse", tool_name=name, tool_input=arguments, tool_use_id=f"toolu_{index}",
                 tool_response=response, duration_ms=1)
        buffer = hooks.data_dir(env) / "sessions" / f"{SESSION}.jsonl"
        claimed = hooks.private_dir(hooks.data_dir(env) / "uploading") / f"{SESSION}.1.jsonl"
        os.rename(buffer, claimed)
        result = upload_buffer(claimed, env)
        run_id = result["run_id"]
        run = anvil.runs[run_id]
        if run["status"] != "sealed_complete":
            raise RuntimeError(f"recording sealed {run['status']}")
        events = anvil.events(run_id)
        manifest = dict(run["manifest"], artifacts=[])

    def digest(value: object) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                         ensure_ascii=False).encode()).hexdigest()

    return export_bundle(str(new_uuid7()), {}, {
        "schema_version": "1", "run_id": run_id, "manifest": manifest, "events": events,
        "manifest_sha256": digest(manifest), "events_sha256": digest(events)})


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as scratch:
        archive = record(Path(scratch))
    Path(sys.argv[1]).write_bytes(archive)
