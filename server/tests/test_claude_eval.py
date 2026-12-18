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
import re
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
    assert mock == "---\ntype: 'fixed'\nexpect:\n  sku: 'A'\n---\n{\"available\": true, \"sku\": \"A\"}\n"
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


# Every recorded value is checked exactly, or the recording is refused
#
# The helpers below stand in for Claude Code 2.1.351: ``input_match`` is tested
# against ``JSON.stringify`` of the call's input, and a ``trace`` regex against
# the run's trace, one JSON line per event, which starts with the init event
# naming the case's working directory. The end-to-end test checks the same
# graders in the real CLI.

CWD = "/tmp/run/claude-eval-a1B2c3/home/cwd"


def stringify(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def trace(calls, cwd: str = CWD) -> str:
    lines = [{"type": "system", "subtype": "init", "cwd": cwd, "session_id": "s", "tools": ["Read"]}]
    for number, (tool, arguments) in enumerate(calls, start=1):
        lines.append({"type": "assistant", "message": {
            "id": f"msg_{number}", "type": "message", "role": "assistant", "model": "m",
            "content": [{"type": "tool_use", "id": f"toolu_{number}", "name": tool, "input": arguments}],
            "stop_reason": None}, "parent_tool_use_id": None, "session_id": "s"})
        lines.append({"type": "user", "message": {"role": "user", "content": [
            {"tool_use_id": f"toolu_{number}", "type": "tool_result", "content": "ok"}]}})
    return "".join(stringify(line) + "\n" for line in lines)


def grader(files, name, case="recorded-session"):
    case_yaml = yaml.safe_load(files[f"{case}/case.yaml"])
    [found] = [item for item in case_yaml["graders"] if item["name"] == name]
    return found


def input_matches(item, arguments) -> bool:
    return re.search(item["input_match"], stringify(arguments)) is not None


def trace_passes(files, calls, cwd: str = CWD) -> bool:
    item = grader(files, "recorded-calls")
    assert item["type"] == "regex" and item["target"] == "trace" and item["match"] == "contains"
    return re.search(item["pattern"], trace(calls, cwd)) is not None


def with_lookup_arguments(arguments) -> bytes:
    def change(events):
        for event in of_type(events, "tool.requested", LOOKUP_TOOL) + of_type(events, "tool.completed",
                                                                               LOOKUP_TOOL):
            event["payload"]["arguments"] = arguments
    return edited(change)


LOOKUP_TOOL = "mcp__inventory__lookup"


def recorded_calls(lookup=None) -> list[tuple[str, dict]]:
    return [(LOOKUP_TOOL, {"sku": "A"} if lookup is None else lookup),
            ("Read", {"file_path": f"{CWD}/notes.txt"}),
            ("Edit", {"file_path": f"{CWD}/notes.txt", "old_string": "hello", "new_string": "hello world"}),
            ("Write", {"file_path": f"{CWD}/summary.txt", "content": "SKU A is available\n"})]


@pytest.mark.parametrize("recorded, regressions", [
    # Keys the expect: guard cannot address by a dotted path.
    ({"q": {"field.name": "x"}}, [{"q": {"field.name": "DIFFERENT"}}, {"q": {"field.name": "x", "y": 1}},
                                  {"q": {}}, {"q": "x"}]),
    ({"filter": {"$gt": 5}}, [{"filter": {"$gt": 6}}, {"filter": {"$gt": "5"}}, {"filter": {"$lt": 5}}]),
    ({"@type": "t", "sku": "A"}, [{"@type": "u", "sku": "A"}, {"sku": "A"}]),
    # Floats, nested nulls, types and array lengths.
    ({"k": 1.5}, [{"k": 99.25}, {"k": "1.5"}, {"k": 15}]),
    ({"q": {"a": None, "b": [1, "x"]}}, [{"q": {"a": "x", "b": [1, "x"]}}, {"q": {"a": None, "b": [1, "x", 2]}},
                                         {"q": {"a": None, "b": ["1", "x"]}}, {"q": {"b": [1, "x"]}},
                                         {"q": {"a": None, "b": [1, "x"]}, "r": None}]),
    ({"n": 7, "flag": True, "none": None}, [{"n": "7", "flag": True, "none": None},
                                            {"n": 7, "flag": "true", "none": None},
                                            {"n": 7, "flag": True, "none": "null"}]),
])
def test_every_recorded_argument_value_is_checked_exactly(recorded, regressions):
    files = export_claude_eval(with_lookup_arguments(recorded))
    call = grader(files, f"call-1-{LOOKUP_TOOL}")
    reordered = dict(reversed(list(recorded.items())))
    assert input_matches(call, recorded) and input_matches(call, reordered)
    for regression in regressions:
        assert not input_matches(call, regression), regression
    assert trace_passes(files, recorded_calls(recorded)) and trace_passes(files, recorded_calls(reordered))
    for regression in regressions:
        assert not trace_passes(files, recorded_calls(regression)), regression


def front_matter(mock: bytes) -> str:
    """The front matter as Claude Code 2.1.351 cuts it: up to the next ``---`` anywhere."""
    text = mock.decode()
    assert text.startswith("---\n")
    return text[4:text.index("---", 4)]


_QUOTED = r'(?:"(?:[ -!#-\[\]-~]|\\.)*"|\'(?:[ -&(-~]|\'\')*\')'
_YAML_LINE = re.compile(rf'( *)(?:- )*(?:(?:[a-z_][a-z0-9_]*|{_QUOTED}):)?'
                        rf'(?: ?(?:{_QUOTED}|-?[0-9]+|true|false|null|\{{\}}|\[\]))?')


def test_yaml_is_unambiguous_for_a_yaml_1_2_reader():
    recorded = {"sku": "1e3", "ref": "0o17", "sha": "1234e56", "sep": "x\u2028y", "para": "a\u2029b",
                "nel": "a\x85b", "bom": "\ufeffz", "note": "A\n---\nB", "dash": "---", "yes": "on",
                "null": "~", "n": 7, "t": True, "emoji": "\U0001F600 \u00e9", "tab": "a\tb"}

    def change(events):
        for event in of_type(events, "tool.requested", LOOKUP_TOOL) + of_type(events, "tool.completed",
                                                                               LOOKUP_TOOL):
            event["payload"]["arguments"] = recorded
        of_type(events, "message.created")[0]["payload"]["content"] = "Look up 1e3\n---\nthen 0o17 \u2028 now"
    files = export_claude_eval(edited(change))
    mock = front_matter(files["mocks/inventory/lookup.md"])
    assert yaml.safe_load(mock) == {"type": "fixed", "expect": recorded}
    case = files["recorded-session/case.yaml"].decode()
    assert yaml.safe_load(case)["execution"]["prompt"] == "Look up 1e3\n---\nthen 0o17 \u2028 now"
    # Every string is quoted printable ASCII (with escapes in double quotes), and every
    # other scalar is an integer, true, false or null, so a YAML 1.1 and a
    # YAML 1.2 reader resolve each scalar the same way.
    for text in (mock, case):
        for line in text.splitlines():
            assert _YAML_LINE.fullmatch(line), line


def test_refuses_arguments_a_case_cannot_check_exactly():
    # JavaScript cannot hold the integer, so the call's input would not be the recorded one.
    refused(with_lookup_arguments({"sku": "A", "n": 2 ** 53}), "ARGUMENT_UNSUPPORTED")
    refused(with_lookup_arguments({"q": [-(2 ** 53 + 1)]}), "ARGUMENT_UNSUPPORTED")

    # Claude Code trims a mock's body as JavaScript trims, which includes a byte order mark.
    def bom(events):
        for event in of_type(events, "tool.completed", LOOKUP_TOOL):
            event["payload"]["result"] = [{"type": "text", "text": "\ufeffok"}]
    refused(edited(bom), "MCP_RESULT_UNSUPPORTED")


@pytest.mark.parametrize("text", [
    "b={{ input.sku }}", "{{input.missing}}", "x {{\ninput.q.r\t}} y", "{{{input.sku}}}",
    "{{ file:notes.txt }}", "{{file:{input.sku}}}", "{{ x }}", "{{", "a{{b"])
def test_refuses_mock_bodies_claude_code_would_template(text):
    # Claude Code fills {{ input.<path> }} from the call's input and {{ file:<name> }}
    # from a fixture, with no escape, so the agent would not be served the recorded text.
    def templated(events):
        for event in of_type(events, "tool.completed", LOOKUP_TOOL):
            event["payload"]["result"] = [{"type": "text", "text": text}]
    refused(edited(templated), "MCP_RESULT_UNSUPPORTED")


def test_mock_bodies_with_braces_the_cli_serves_as_is_are_exported():
    def braces(events):
        for event in of_type(events, "tool.completed", LOOKUP_TOOL):
            event["payload"]["result"] = [{"type": "text", "text": "{input.sku} } {} ${x} $1 }}"}]
    files = export_claude_eval(edited(braces))
    assert files["mocks/inventory/lookup.md"].endswith(b"{input.sku} } {} ${x} $1 }}\n")


def test_built_in_calls_are_checked_exactly_in_the_working_directory():
    files = export_claude_eval(PINNED.read_bytes())
    calls = recorded_calls()
    assert trace_passes(files, calls)
    # Claude Code adds Edit's default replace_all and may reorder the input.
    read, edit, write = calls[1:]
    normalized = ("Edit", {"replace_all": False, **edit[1]})
    assert trace_passes(files, [calls[0], read, normalized, write])
    assert input_matches(grader(files, "call-3-Edit"), normalized[1])
    regressions = {
        "replace_all": [calls[0], read, ("Edit", {**edit[1], "replace_all": True}), write],
        "extra argument": [calls[0], read, edit, ("Write", {**write[1], "mode": "append"})],
        "subdirectory": [calls[0], read, edit, ("Write", {**write[1], "file_path": f"{CWD}/sub/summary.txt"})],
        "outside": [calls[0], read, edit, ("Write", {**write[1], "file_path": "/tmp/other/summary.txt"})],
        "dot segment": [calls[0], ("Read", {"file_path": f"{CWD}/./notes.txt"}), edit, write],
        "order": [calls[0], read, write, edit],
        "missing": [calls[0], read, edit],
    }
    for name, regression in regressions.items():
        assert not trace_passes(files, regression), name
    assert not input_matches(grader(files, "call-3-Edit"), {**edit[1], "replace_all": True})
    assert not input_matches(grader(files, "call-4-Write"), {**write[1], "mode": "append"})


def test_a_relative_path_fails_recorded_calls_and_call_n_only_without_a_directory():
    """`call-<n>` matches a built-in call's `file_path` by its `/<relative path>` suffix;
    `recorded-calls` matches it as the working directory plus that path."""
    files = export_claude_eval(PINNED.read_bytes())
    calls = recorded_calls()
    read = grader(files, "call-2-Read")
    for path, call_n_passes in (("./notes.txt", True), (f"{CWD}/./notes.txt", True),
                                ("notes.txt", False)):
        relative = [calls[0], ("Read", {"file_path": path}), *calls[2:]]
        assert input_matches(read, relative[1][1]) is call_n_passes, path
        assert not trace_passes(files, relative), path


def test_refuses_file_paths_a_grader_could_not_tell_apart():
    def nested(events):
        for event in events:
            payload = event["payload"]
            if payload.get("tool_name") == "Write" and "arguments" in payload:
                payload["arguments"]["file_path"] = payload["arguments"]["file_path"].replace(
                    "summary.txt", "sub/notes.txt")
            if payload.get("label") == "claude_code.file_change" and payload["state"]["path"] == "summary.txt":
                payload["state"]["path"] = "sub/notes.txt"
                payload["state"]["before"]["path"] = payload["state"]["after"]["path"] = "sub/notes.txt"
    refused(edited(nested), "AMBIGUOUS_PATHS")


@pytest.mark.parametrize("name", ["results", "mocks", "Bad_Name", "-x", ""])
def test_refuses_case_names_claude_code_would_not_run(name):
    refused(PINNED.read_bytes(), "INVALID_CASE_NAME", case_name=name)


def test_cli_operator_input_errors_exit_1(tmp_path, capsys):
    assert cli.main(["export", "claude-eval", str(PINNED), "--out", str(tmp_path / "a"),
                     "--case-name", "Bad_Name"]) == 1
    assert "INVALID_CASE_NAME" in capsys.readouterr().err
    tools = tmp_path / "tools.json"
    tools.write_text(json.dumps({"not": "a tools list"}))
    assert cli.main(["export", "claude-eval", str(PINNED), "--out", str(tmp_path / "b"),
                     "--tools", f"inventory={tools}"]) == 1
    assert "INVALID_TOOLS" in capsys.readouterr().err
    tools.write_text(json.dumps({"tools": [dict(LOOKUP, name="reserve")]}))
    assert cli.main(["export", "claude-eval", str(PINNED), "--out", str(tmp_path / "c"),
                     "--tools", f"inventory={tools}"]) == 1
    assert "TOOL_UNDECLARED" in capsys.readouterr().err
    assert not any((tmp_path / name).exists() for name in "abc")
