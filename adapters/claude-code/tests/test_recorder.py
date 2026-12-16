"""The recorder without the Claude Code CLI: hooks, planning, upload and gaps.

These run everywhere the repository's Python environment does. Uploads go to
``local_anvil.LocalAnvil`` on 127.0.0.1, or to a closed port on 127.0.0.1.
"""

from __future__ import annotations

import io
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from anvil_claude_code import SUPPORTED_CLAUDE_CODE, files, hooks
from anvil_claude_code.upload import plan, upload_buffer
from local_anvil import PROJECT, LocalAnvil

PACKAGE = Path(__file__).resolve().parents[1]
HOOK = PACKAGE / "plugin" / "hooks" / "anvil_hook.py"
SESSION = "5f0c7a52-3a1e-4d2a-9d6e-000000000346"
KEY = "anvil-unit-capture-key-0346"
SECRET = "gh" + "p_" + "UnitC4n4ry" * 4


def config(tmp_path: Path, url: str) -> dict[str, str]:
    data = tmp_path / "plugin-data"
    data.mkdir(exist_ok=True)
    return {"ANVIL_URL": url, "ANVIL_API_KEY": KEY, "ANVIL_PROJECT_ID": PROJECT,
            "CLAUDE_PLUGIN_DATA": str(data)}


def closed_url() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}/v1"


def hook(event: str, work: Path, transcript: Path, **fields) -> dict:
    return {"session_id": SESSION, "transcript_path": str(transcript), "cwd": str(work),
            "hook_event_name": event, **fields}


def transcript_entries(work: Path, version: str = SUPPORTED_CLAUDE_CODE) -> list[dict]:
    def entry(kind: str, message: dict, **extra) -> dict:
        return {"type": kind, "version": version, "sessionId": SESSION, "message": message, **extra}
    write = {"type": "tool_use", "id": "toolu_1", "name": "Write",
             "input": {"file_path": str(work / "a.txt"), "content": "new\n"}}
    bash = {"type": "tool_use", "id": "toolu_2", "name": "Bash", "input": {"command": "cat token.txt"}}
    return [
        {"type": "queue-operation"},
        entry("user", {"role": "user", "content": "do it"}),
        entry("user", {"role": "user", "content": "injected reminder"}, isMeta=True),
        entry("assistant", {"id": "msg_1", "model": "m", "role": "assistant", "content": [write]}),
        entry("user", {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1",
                                                     "content": "ok", "is_error": False}]}),
        entry("assistant", {"id": "msg_2", "model": "m", "role": "assistant", "content": [bash]}),
        entry("user", {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_2",
                                                     "content": SECRET, "is_error": False}]}),
        entry("assistant", {"id": "msg_x", "model": "m", "role": "assistant",
                            "content": [{"type": "text", "text": "subagent"}]}, isSidechain=True),
        entry("assistant", {"id": "msg_3", "model": "m", "role": "assistant",
                            "content": [{"type": "text", "text": "done"}]}),
    ]


def record_session(tmp_path: Path, env: dict[str, str], version: str = SUPPORTED_CLAUDE_CODE) -> Path:
    """Drive the real hook code through one session, without handing off."""
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text("old\n")
    (work / "token.txt").write_text(SECRET + "\n")
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("".join(json.dumps(e) + "\n" for e in transcript_entries(work, version)))
    write_input = {"file_path": str(work / "a.txt"), "content": "new\n"}
    hooks.record(hook("SessionStart", work, transcript, source="startup"), env, str(HOOK))
    hooks.record(hook("PreToolUse", work, transcript, tool_name="Write", tool_input=write_input,
                      tool_use_id="toolu_1"), env, str(HOOK))
    (work / "a.txt").write_text("new\n")
    hooks.record(hook("PostToolUse", work, transcript, tool_name="Write", tool_input=write_input,
                      tool_use_id="toolu_1", tool_response={"type": "update"}), env, str(HOOK))
    bash_input = {"command": "cat token.txt"}
    hooks.record(hook("PreToolUse", work, transcript, tool_name="Bash", tool_input=bash_input,
                      tool_use_id="toolu_2"), env, str(HOOK))
    hooks.record(hook("PostToolUse", work, transcript, tool_name="Bash", tool_input=bash_input,
                      tool_use_id="toolu_2", tool_response={"stdout": SECRET, "stderr": ""},
                      duration_ms=3), env, str(HOOK))
    buffer = hooks.data_dir(env) / "sessions" / f"{SESSION}.jsonl"
    claimed = hooks.private_dir(hooks.data_dir(env) / "uploading") / f"{SESSION}.1.jsonl"
    os.rename(buffer, claimed)
    return claimed


def gaps(env: dict[str, str]) -> list[dict]:
    path = hooks.data_dir(env) / "capture-gaps.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_upload_seals_a_run_with_redacted_tool_output_and_restore_data(tmp_path):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        result = upload_buffer(record_session(tmp_path, env), env)
    [run_id] = anvil.runs
    assert result["state"] == "seal_requested" and result["run_id"] == run_id
    assert anvil.runs[run_id]["status"] == "sealed_complete"
    stored = anvil.events(run_id)
    assert [e["type"] for e in stored] == [
        "run.started", "state.checkpoint", "message.created", "tool.requested", "tool.completed",
        "state.checkpoint", "tool.requested", "tool.completed", "message.created",
        "state.checkpoint", "run.completed"]
    assert stored[2]["payload"]["content"] == "do it"
    change = stored[5]["payload"]["state"]
    assert change["before"]["content"] == "old\n" and change["after"]["content"] == "new\n"
    assert SECRET not in json.dumps(stored)
    assert stored[7]["payload"]["result"]["stdout"] == "[REDACTED]"
    assert gaps(env) == []
    assert not list((hooks.data_dir(env) / "uploading").iterdir())
    assert json.loads((hooks.data_dir(env) / "results" / f"{SESSION}.1.json").read_text()) == result


def test_unreachable_anvil_records_a_local_capture_gap_without_content(tmp_path):
    env = config(tmp_path, closed_url())
    buffer = record_session(tmp_path, env)
    result = upload_buffer(buffer, env)
    assert result["state"] == "capture_gap" and result["run_id"] is None
    [gap] = gaps(env)
    assert gap["session_id"] == SESSION and gap["reason"] == "exporter_failure"
    assert not buffer.exists()
    stored = "".join(p.read_text() for p in hooks.data_dir(env).rglob("*") if p.is_file())
    assert SECRET not in stored


def test_unsupported_claude_code_version_is_not_uploaded(tmp_path):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        result = upload_buffer(record_session(tmp_path, env, version="9.9.9"), env)
    assert anvil.requests == []
    assert result["state"] == "capture_gap"
    assert [g["detail"] for g in gaps(env)] == ["unsupported Claude Code version"]


def test_missing_hook_evidence_becomes_a_gap_and_seals_incomplete(tmp_path):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        buffer = record_session(tmp_path, env)
        # Drop the Bash call's PostToolUse record, as a hook that timed out would.
        lines = [line for line in buffer.read_text().splitlines()
                 if not ('"PostToolUse"' in line and '"toolu_2"' in line)]
        buffer.write_text("\n".join(lines) + "\n")
        result = upload_buffer(buffer, env)
    [run_id] = anvil.runs
    assert result["acknowledged_incomplete"] and result["gaps"] == 1
    assert anvil.runs[run_id]["status"] == "sealed_incomplete"
    [gap] = [e for e in anvil.events(run_id) if e["type"] == "capture.gap"]
    assert gap["payload"]["detail"] == "Bash call has no recorded outcome"
    assert gap["payload"]["after_sequence"] == gap["sequence"] - 1


def test_plan_never_invents_tool_events():
    entries = [
        {"type": "assistant", "message": {"id": "m", "content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}},
            {"type": "tool_use", "id": "t2", "name": "Read", "input": {}},
            {"type": "tool_use", "id": "t3", "name": "Edit", "input": {}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t2", "content": "denied", "is_error": True}]}},
    ]
    def pre(call, name, **extra):
        return {"hook": "PreToolUse", "payload": {"tool_use_id": call, "tool_name": name,
                                                  "tool_input": {}}, **extra}
    records = [pre("t2", "Read"), pre("t3", "Edit", file={"path": "x", "exists": False}),
               {"hook": "PostToolUse", "payload": {"tool_use_id": "t3", "tool_name": "Edit",
                                                   "tool_response": {}}}]
    steps = plan(records, entries)
    described = [(s["type"], s["payload"].get("tool_name") or s["payload"].get("detail")) for s in steps]
    assert described == [
        ("capture.gap", "session start was not recorded"),
        ("capture.gap", "Bash call has no hook evidence"),
        ("tool.requested", "Read"), ("tool.failed", "Read"),
        ("tool.requested", "Edit"), ("tool.completed", "Edit"),
        ("capture.gap", "Edit call is missing file restore data"),
    ]


def test_snapshot_and_manifest_are_bounded_and_never_follow_links(tmp_path):
    (tmp_path / "big.bin").write_bytes(b"x" * (files.MAX_INLINE_BYTES + 1))
    (tmp_path / "blob").write_bytes(b"\xff\xfe")
    (tmp_path / "link").symlink_to("/etc/passwd")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref")
    assert files.snapshot("big.bin", str(tmp_path))["omitted"] == "size"
    assert files.snapshot("blob", str(tmp_path))["omitted"] == "binary"
    assert files.snapshot("link", str(tmp_path)) == {
        "path": "link", "exists": True, "kind": "symlink", "target": "/etc/passwd"}
    assert files.snapshot("../outside", str(tmp_path))["outside_workspace"] is True
    tree = files.manifest(str(tmp_path))
    assert [f["path"] for f in tree["files"]] == ["big.bin", "blob"] and tree["complete"]


def test_hooks_do_nothing_unless_configured(tmp_path):
    env = config(tmp_path, closed_url())
    del env["ANVIL_API_KEY"]
    hooks.record(hook("SessionStart", tmp_path, tmp_path / "t.jsonl"), env, str(HOOK))
    assert list((tmp_path / "plugin-data").iterdir()) == []


def test_hooks_refuse_a_data_directory_others_can_read(tmp_path):
    env = config(tmp_path, closed_url())
    (tmp_path / "plugin-data" / "recorder").mkdir(mode=0o755)
    os.chmod(tmp_path / "plugin-data" / "recorder", 0o755)
    with pytest.raises(hooks.Unsafe):
        hooks.record(hook("SessionStart", tmp_path, tmp_path / "t.jsonl"), env, str(HOOK))


@pytest.mark.parametrize("stdin", [b"", b"not json", b"[]", json.dumps({"hook_event_name": "PreToolUse",
                                                                         "session_id": "../escape"}).encode()])
def test_hook_entry_point_prints_nothing_and_exits_zero(tmp_path, stdin):
    env = {"PATH": "/usr/bin:/bin", **config(tmp_path, closed_url())}
    done = subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True, env=env,
                          timeout=30)
    assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")
    assert list((tmp_path / "plugin-data").iterdir()) == []


def test_main_swallows_errors(monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{")))
    assert hooks.main(["anvil_hook.py"]) == 0
