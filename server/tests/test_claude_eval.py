"""``anvil export claude-eval``: a ``claude plugin eval`` case from a sealed recording (ANVIL-089).

The pinned recording ``claude_eval/recording.anvil`` was recorded by the
Claude Code recorder's own hooks and uploader
(``adapters/claude-code/tests/claude_eval_session.py``): one MCP call, then
``Read``, ``Edit`` and ``Write`` on ``notes.txt`` and ``summary.txt``. Its export
is compared byte for byte with ``claude_eval/golden/``. Every refusal test
re-seals a changed copy of that recording, so only the change is refused.

``adapters/claude-code/tests/test_claude_eval_e2e.py`` runs the exported case
in the real ``claude plugin eval``.
"""

import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from anvil_server import cli
from anvil_server.bundles import export_bundle, import_bundle, sealed_summary
from anvil_server.canonical import tool_schema_digest
from anvil_server.claude_eval import (EXPORT_VERSION, ClaudeEvalError, export_claude_eval,
                                      write_export)
from anvil_server.events import Event
from anvil_server.identifiers import new_uuid7
from anvil_server.policy import enforce
from anvil_server.sealing import seal

HERE = Path(__file__).resolve().parent / "claude_eval"
PINNED = HERE / "recording.anvil"
GOLDEN = HERE / "golden"
LOOKUP = {"name": "lookup", "description": "Look up stock for a SKU.",
          "inputSchema": {"type": "object", "properties": {"sku": {"type": "string"}},
                          "required": ["sku"]}}


def golden_files() -> dict[str, bytes]:
    return {str(path.relative_to(GOLDEN)): path.read_bytes()
            for path in sorted(GOLDEN.rglob("*")) if path.is_file()}


def pinned_events() -> list[dict]:
    manifest, _ = import_bundle(PINNED.read_bytes())
    return manifest["recording"]["events"]


def reseal(events: list[dict], *, completeness_gap: bool = False, schema_version: str = "2") -> bytes:
    """The pinned recording's events, edited, sealed again as the server seals them."""
    run = events[0]["run_id"]
    if completeness_gap:
        gap = json.loads(json.dumps(events[-1]))
        gap.update(event_id=str(new_uuid7()), type="capture.gap", invocation_id=None,
                   payload={"reason": "unknown", "detail": "a call has no hook evidence", "replay_safe": False})
        events = events[:-1] + [gap, events[-1]]
    project = "0199b167-0000-7000-8000-0000000000c1"
    parsed = []
    for sequence, item in enumerate(events):
        stored, _ = enforce(item["type"], item["payload"])
        parsed.append(Event.model_validate({**item, "sequence": sequence, "payload": stored,
                                            "replay_safe": stored.get("replay_safe", False)}))
    manifest = seal(run, project, sealed_summary(parsed, schema_version),
                    [{"stream_id": str(parsed[0].stream_id), "terminal": True}], [],
                    completeness_gap, schema_version=schema_version)
    manifest["artifacts"] = []
    dumped = [event.model_dump(mode="json") for event in parsed]

    def digest(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                         ensure_ascii=False).encode()).hexdigest()

    return export_bundle(str(new_uuid7()), {}, {
        "schema_version": "1", "run_id": run, "manifest": manifest, "events": dumped,
        "manifest_sha256": digest(manifest), "events_sha256": digest(dumped)})


def edited(change) -> bytes:
    events = json.loads(json.dumps(pinned_events()))
    change(events)
    return reseal(events)


def refused(archive: bytes, code: str, **options) -> None:
    with pytest.raises(ClaudeEvalError) as error:
        export_claude_eval(archive, **options)
    assert error.value.code == code


def of_type(events, kind, tool=None):
    return [event for event in events if event["type"] == kind
            and (tool is None or event["payload"].get("tool_name") == tool)]


# Golden files


def test_export_of_the_pinned_recording_matches_the_golden_files():
    assert export_claude_eval(PINNED.read_bytes(), tools={"inventory": [LOOKUP]}) == golden_files()


def test_export_is_deterministic_and_independent_of_the_archive_wrapper():
    first = export_claude_eval(PINNED.read_bytes(), tools={"inventory": [LOOKUP]})
    # The same recording in a new archive (another archive id) exports the same bytes.
    again = export_claude_eval(reseal(pinned_events()), tools={"inventory": [LOOKUP]})
    assert export_claude_eval(PINNED.read_bytes(), tools={"inventory": [LOOKUP]}) == first
    assert again == first


def test_golden_case_holds_the_recorded_prompt_and_deterministic_graders_only():
    files = golden_files()
    case = yaml.safe_load(files["recorded-session/case.yaml"])
    assert case["execution"]["prompt"] == ("Check stock for SKU A, then update notes.txt and "
                                           "write summary.txt.")
    assert case["context"] == {"scaffold_script": "scaffold.sh"}
    assert {grader["type"] for grader in case["graders"]} <= {"tool_used", "tool_order", "file_exists",
                                                             "regex"}
    assert all(grader.get("target") == "trace" for grader in case["graders"] if grader["type"] == "regex")
    mock = files["mocks/inventory/lookup.md"].decode()
    assert mock == '---\ntype: fixed\nexpect:\n  sku: A\n---\n{"available": true, "sku": "A"}\n'
    assert json.loads(files["mocks/inventory/_tools.json"]) == {"tools": [LOOKUP]}
    provenance = json.loads(files["recorded-session/anvil-export.json"])
    assert provenance["export_version"] == EXPORT_VERSION
    assert provenance["allow_tools"] == ["Edit", "Write", "mcp__inventory__lookup"]


def test_scaffold_restores_the_recorded_files_and_writes_nothing_else(tmp_path):
    files = export_claude_eval(PINNED.read_bytes())
    script = tmp_path / "scaffold.sh"
    script.write_bytes(files["recorded-session/scaffold.sh"])
    work = tmp_path / "work"
    work.mkdir()
    subprocess.run(["sh", str(script)], cwd=work, check=True, env={"PATH": os.defpath})
    # notes.txt as it was before the session; summary.txt did not exist; README.md
    # was never touched, so its content was never recorded and is not restored.
    assert {path.name: path.read_bytes() for path in work.iterdir()} == {"notes.txt": b"hello\n"}
    assert (work / "notes.txt").stat().st_mode & 0o777 == 0o644


def test_scaffold_restores_bytes_a_shell_would_interpret(tmp_path):
    awkward = "it's 100% $HOME `id` \\n \u00e9\n\ttab\n"

    def change(events):
        for event in of_type(events, "state.checkpoint"):
            state = event["payload"]["state"]
            if event["payload"]["label"] == "claude_code.file_change" and state["path"] == "notes.txt":
                state["before"].update(content=awkward, size=len(awkward.encode()),
                                       sha256=hashlib.sha256(awkward.encode()).hexdigest())
    files = export_claude_eval(edited(change))
    script = tmp_path / "scaffold.sh"
    script.write_bytes(files["recorded-session/scaffold.sh"])
    subprocess.run(["sh", str(script)], cwd=tmp_path, check=True, env={"PATH": os.defpath})
    assert (tmp_path / "notes.txt").read_bytes() == awkward.encode()


def test_without_declarations_no_tools_file_is_written():
    files = export_claude_eval(PINNED.read_bytes())
    assert "mocks/inventory/_tools.json" not in files
    assert files["mocks/inventory/lookup.md"] == golden_files()["mocks/inventory/lookup.md"]


def test_write_export_refuses_a_directory_that_is_not_empty(tmp_path):
    files = export_claude_eval(PINNED.read_bytes())
    write_export(files, tmp_path / "evals")
    assert (tmp_path / "evals" / "recorded-session" / "scaffold.sh").stat().st_mode & 0o777 == 0o755
    with pytest.raises(FileExistsError):
        write_export(files, tmp_path / "evals")


# Refusals: anything a case cannot reproduce faithfully fails closed


def test_refuses_an_incomplete_or_unattested_recording():
    refused(reseal(pinned_events(), completeness_gap=True), "RECORDING_INCOMPLETE")
    refused(reseal(pinned_events(), schema_version="1"), "RECORDING_NOT_ATTESTED")
    refused(b"not an archive", "RECORDING_INVALID")


def test_refuses_built_in_tools_that_could_reach_past_the_scaffold():
    def bash(events):
        for event in of_type(events, "tool.requested", "Read") + of_type(events, "tool.completed", "Read"):
            event["payload"]["tool_name"] = "Bash"
            event["payload"]["arguments"] = {"command": "cat notes.txt"}
    refused(edited(bash), "UNSUPPORTED_TOOL")


def test_refuses_a_read_of_a_file_the_recording_does_not_hold():
    def readme(events):
        for event in of_type(events, "tool.requested", "Read") + of_type(events, "tool.completed", "Read"):
            event["payload"]["arguments"]["file_path"] = (
                event["payload"]["arguments"]["file_path"].replace("notes.txt", "README.md"))
    refused(edited(readme), "RESTORE_INCOMPLETE")


def test_refuses_restore_data_that_is_not_byte_for_byte():
    def omitted(events):
        for event in of_type(events, "state.checkpoint"):
            state = event["payload"]["state"]
            if event["payload"]["label"] == "claude_code.file_change" and state["path"] == "notes.txt":
                del state["before"]["content"]
                state["before"]["omitted"] = "size"
    refused(edited(omitted), "RESTORE_INCOMPLETE")

    def tampered(events):
        for event in of_type(events, "state.checkpoint"):
            state = event["payload"]["state"]
            if event["payload"]["label"] == "claude_code.file_change" and state["path"] == "notes.txt":
                state["before"]["content"] = "changed\n"
    refused(edited(tampered), "RESTORE_INCOMPLETE")


def test_refuses_a_path_that_would_leave_the_scaffold():
    def escape(events):
        for event in events:
            payload = event["payload"]
            if payload.get("tool_name") == "Write":
                payload["arguments"]["file_path"] = payload["arguments"]["file_path"].replace(
                    "summary.txt", "../summary.txt")
            if payload.get("label") == "claude_code.file_change" and payload["state"]["path"] == "summary.txt":
                for key in ("path",):
                    payload["state"][key] = "../summary.txt"
                payload["state"]["before"]["path"] = payload["state"]["after"]["path"] = "../summary.txt"
    refused(edited(escape), "RESTORE_UNSAFE_PATH")


def test_refuses_changes_no_recorded_edit_explains():
    def unattributed(events):
        for event in of_type(events, "state.checkpoint"):
            if event["payload"]["label"] == "claude_code.working_tree.end":
                event["payload"]["state"]["unattributed_changes"] = [
                    {"path": "build.txt", "before": None, "after": {"path": "build.txt", "exists": False}}]
    refused(edited(unattributed), "RESTORE_INCOMPLETE")


def test_refuses_mcp_calls_one_fixed_mock_cannot_answer():
    def twice(events):
        index = events.index(of_type(events, "tool.completed", "mcp__inventory__lookup")[0])
        copies = []
        for event in events[index - 1:index + 1]:
            copy = json.loads(json.dumps(event))
            copy["event_id"] = str(new_uuid7())
            copy["payload"]["arguments"] = {"sku": "B"}
            copies.append(copy)
        invocation = str(new_uuid7())
        for copy in copies:
            copy["invocation_id"] = invocation
        events[index + 1:index + 1] = copies
    refused(edited(twice), "MCP_CALLS_DIVERGE")

    def padded(events):
        for event in of_type(events, "tool.completed", "mcp__inventory__lookup"):
            event["payload"]["result"] = [{"type": "text", "text": " padded "}]
    refused(edited(padded), "MCP_RESULT_UNSUPPORTED")

    def failed(events):
        for event in of_type(events, "tool.completed", "mcp__inventory__lookup"):
            event["type"] = "tool.failed"
            event["payload"] = {"tool_name": "mcp__inventory__lookup", "arguments": {"sku": "A"},
                                "error": {"type": "Boom", "message": "x"}}
    refused(edited(failed), "TOOL_FAILED")


def test_refuses_more_than_one_prompt_and_redacted_values():
    def second_prompt(events):
        prompt = json.loads(json.dumps(of_type(events, "message.created")[0]))
        prompt["event_id"] = str(new_uuid7())
        events.insert(len(events) - 1, prompt)
    refused(edited(second_prompt), "PROMPT_UNSUPPORTED")

    def redacted(events):
        for event in of_type(events, "tool.completed", "mcp__inventory__lookup"):
            event["payload"]["redactions"] = ["/result/0/text"]
    refused(edited(redacted), "RECORDING_REDACTED")


def test_refuses_declarations_that_do_not_cover_or_match_the_recording():
    other = dict(LOOKUP, name="reserve")
    refused(PINNED.read_bytes(), "TOOL_UNDECLARED", tools={"inventory": [other]})
    refused(PINNED.read_bytes(), "SERVER_NOT_RECORDED", tools={"inventory": [LOOKUP], "billing": [LOOKUP]})

    def digest(events):
        for event in of_type(events, "tool.requested", "mcp__inventory__lookup"):
            event["payload"]["arguments_schema_digest"] = tool_schema_digest({"type": "object"})
    refused(edited(digest), "TOOL_SCHEMA_MISMATCH", tools={"inventory": [LOOKUP]})


# The command


def test_cli_writes_the_export_and_reports_it(tmp_path, capsys):
    tools = tmp_path / "inventory.json"
    tools.write_text(json.dumps({"tools": [LOOKUP]}))
    out = tmp_path / "evals"
    code = cli.main(["export", "claude-eval", str(PINNED), "--out", str(out),
                     "--tools", f"inventory={tools}"])
    assert code == 0
    written = {str(path.relative_to(out)): path.read_bytes() for path in sorted(out.rglob("*")) if path.is_file()}
    assert written == golden_files()
    report = json.loads(capsys.readouterr().out)
    assert report["files"] == sorted(golden_files())
    assert report["command"][:3] == ["claude", "plugin", "eval"]
    assert "--allow-real-servers" not in report["command"]


def test_cli_exit_codes(tmp_path, capsys):
    assert cli.main(["export", "claude-eval", str(tmp_path / "missing.anvil"), "--out", str(tmp_path / "a")]) == 1
    archive = tmp_path / "incomplete.anvil"
    archive.write_bytes(reseal(pinned_events(), completeness_gap=True))
    assert cli.main(["export", "claude-eval", str(archive), "--out", str(tmp_path / "b")]) == 2
    assert "RECORDING_INCOMPLETE" in capsys.readouterr().err
    assert not (tmp_path / "b").exists()
    (tmp_path / "c").mkdir()
    (tmp_path / "c" / "keep").write_text("x")
    assert cli.main(["export", "claude-eval", str(PINNED), "--out", str(tmp_path / "c")]) == 1
    assert cli.main(["export", "claude-eval", str(PINNED), "--out", str(tmp_path / "d"),
                     "--tools", "inventory"]) == 1
