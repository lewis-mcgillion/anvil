"""Black-box tests for `anvil policy replay`: run the CLI as a process, check output and exit codes."""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
CONFORMANCE = ROOT / "fixtures/conformance/v1"
GOLDEN = ROOT / "fixtures/policy-replay/v1"
REPORTS = ROOT / "fixtures/policy-replay/v2"      # golden reports of the current evaluator version
SUCCEEDED = CONFORMANCE / "parallel-calls.json"   # inventory.lookup twice, run succeeded
FAILED = CONFORMANCE / "errors.json"               # payments.charge, run failed
UNPROJECTABLE = CONFORMANCE / "missing-events.json"


def anvil(*arguments: str, env: dict[str, str] | None = None) -> SimpleNamespace:
    """Run the CLI entry point in-process: argv in, exit code and both streams out."""
    from anvil_server.cli import main

    stdout, stderr = io.StringIO(), io.StringIO()
    saved = os.environ.pop("ANVIL_TOKEN", None)
    try:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["policy", "replay", *arguments])
    finally:
        if saved is not None:
            os.environ["ANVIL_TOKEN"] = saved
    return SimpleNamespace(returncode=code, stdout=stdout.getvalue(), stderr=stderr.getvalue())


def test_the_installed_entry_point_runs_as_a_process(tmp_path):
    policy = tmp_path / "deny.json"
    policy.write_text(json.dumps({"schema_version": "1", "default": "allow", "rules": [
        {"id": "no-inventory", "effect": "deny", "match": {"tool": "inventory.*"}}]}))
    environment = {**os.environ,
                   "PYTHONPATH": os.pathsep.join([str(ROOT / "server"), str(ROOT / "sdk/python")])}
    result = subprocess.run([sys.executable, "-m", "anvil_server.cli", "policy", "replay",
                             "--baseline", str(GOLDEN / "baseline.json"), "--proposed", str(policy),
                             "--recording", str(SUCCEEDED)], capture_output=True, text=True,
                            env=environment, timeout=60)
    assert result.returncode == 4, result.stderr
    assert json.loads(result.stdout)["blocked_successful_runs"] == ["00000000-0000-7000-8000-000000000101"]


@pytest.fixture
def policies(tmp_path: Path) -> dict[str, Path]:
    def write(name: str, *rules: dict, default: str = "allow") -> Path:
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps({"schema_version": "1", "default": default, "rules": list(rules)}))
        return path

    return {
        "allow": write("allow"),
        "deny-inventory": write("deny-inventory", {"id": "no-inventory", "effect": "deny",
                                                   "match": {"tool": "inventory.*"}}),
        "deny-payments": write("deny-payments", {"id": "no-payments", "effect": "deny",
                                                 "match": {"tool": "payments.*"}}),
    }


def replay(policies, proposed: str, *recordings: Path, extra: tuple[str, ...] = ()):
    arguments = ["--baseline", str(policies["allow"]), "--proposed", str(policies[proposed])]
    for recording in recordings:
        arguments += ["--recording", str(recording)]
    return anvil(*arguments, *extra)


class TestGate:
    def test_blocking_a_successful_run_exits_4(self, policies):
        result = replay(policies, "deny-inventory", SUCCEEDED, FAILED)
        assert result.returncode == 4, result.stderr
        output = json.loads(result.stdout)
        assert output["blocked_successful_runs"] == ["00000000-0000-7000-8000-000000000101"]
        assert output["summary"] == {"unchanged": 1, "newly_blocked": 2, "newly_allowed": 0,
                                     "newly_needs_approval": 0, "indeterminate": 0, "unevaluated": 0}
        assert [run["run_id"] for run in output["runs"]] == ["00000000-0000-7000-8000-000000000101",
                                                            "00000000-0000-7000-8000-000000000201"]

    def test_blocking_only_a_failed_run_exits_0(self, policies):
        result = replay(policies, "deny-payments", SUCCEEDED, FAILED)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["summary"]["newly_blocked"] == 1

    def test_any_block_counts_failed_runs_too(self, policies):
        result = replay(policies, "deny-payments", FAILED, extra=("--fail-on", "any-block"))
        assert result.returncode == 4

    def test_never_reports_but_does_not_gate(self, policies):
        result = replay(policies, "deny-inventory", SUCCEEDED, extra=("--fail-on", "never"))
        assert result.returncode == 0
        assert json.loads(result.stdout)["blocked_successful_runs"]

    def test_no_change_exits_0(self, policies):
        result = replay(policies, "allow", SUCCEEDED, FAILED, extra=("--fail-on", "any-block"))
        assert result.returncode == 0
        assert json.loads(result.stdout)["summary"]["unchanged"] == 3


class TestReports:
    def test_json_matches_the_golden_report(self):
        result = anvil("--baseline", str(REPORTS / "baseline.json"), "--proposed", str(REPORTS / "proposed.json"),
                       "--recording", str(CONFORMANCE / "retries.json"))
        assert result.returncode == 0, result.stderr
        [run] = json.loads(result.stdout)["runs"]
        assert run["report"] == json.loads((REPORTS / "reports/retries.json").read_text())
        index = json.loads((REPORTS / "index.json").read_text())
        assert run["report_hash"] == next(entry["sha256"] for entry in index["reports"]
                                          if entry["fixture"] == "retries")

    def test_markdown_lists_the_changed_calls(self, policies):
        result = replay(policies, "deny-inventory", SUCCEEDED, extra=("--format", "markdown"))
        assert result.returncode == 4
        assert result.stdout.startswith("# Policy replay\n")
        assert "| newly_blocked | 2 |" in result.stdout
        assert ("| `inventory.lookup` | — | allow (default) | deny (no-inventory) | newly_blocked |"
                in result.stdout)
        assert "**Would block previously successful runs:** `00000000-0000-7000-8000-000000000101`" in result.stdout


class TestFailures:
    def test_an_unprojectable_recording_exits_2_after_reporting(self, policies):
        result = replay(policies, "deny-inventory", UNPROJECTABLE, SUCCEEDED)
        assert result.returncode == 2
        output = json.loads(result.stdout)
        assert output["unprojectable_runs"] == ["00000000-0000-7000-8000-000000000401"]

    def test_a_recording_with_no_canonical_form_exits_2_without_a_traceback(self, policies, tmp_path):
        from anvil_server.canonical import NO_CANONICAL_FORM

        document = json.loads(SUCCEEDED.read_text())
        document["events"][1]["payload"]["arguments"]["sku"] = 2**60  # past +/-(2^53 - 1)
        huge = tmp_path / "huge.json"
        huge.write_text(json.dumps(document))
        result = replay(policies, "deny-inventory", huge, FAILED)
        assert result.returncode == 2, result.stderr
        assert "Traceback" not in result.stderr and "Traceback" not in result.stdout
        output = json.loads(result.stdout)
        assert output["unprojectable_runs"] == ["00000000-0000-7000-8000-000000000101"]
        [unprojectable] = [run for run in output["runs"] if run["error"]]
        assert unprojectable["error"] == "recording cannot be projected: " + NO_CANONICAL_FORM
        assert output["blocked_successful_runs"] == []

        markdown = replay(policies, "deny-inventory", huge, extra=("--format", "markdown"))
        assert markdown.returncode == 2, markdown.stderr
        assert "Traceback" not in markdown.stderr
        assert [line for line in markdown.stdout.splitlines() if NO_CANONICAL_FORM in line] == [
            f"Not evaluated: `recording cannot be projected: {NO_CANONICAL_FORM}`"]

    def test_an_incomplete_recording_exits_2_after_reporting(self, policies):
        incomplete = GOLDEN / "recordings/unmatched-completion.json"
        result = replay(policies, "deny-payments", incomplete, FAILED)
        assert result.returncode == 2, result.stderr
        output = json.loads(result.stdout)
        assert output["incomplete_runs"] == [str(incomplete)]
        assert output["unprojectable_runs"] == []
        assert output["summary"]["unevaluated"] == 1

    def test_a_recording_without_a_terminal_event_exits_2(self, policies, tmp_path):
        events = [event for event in json.loads(SUCCEEDED.read_text())["events"] if event["type"] != "run.completed"]
        tail_lost = tmp_path / "tail-lost.json"
        tail_lost.write_text(json.dumps({"events": events}))
        result = replay(policies, "allow", tail_lost)
        assert result.returncode == 2, result.stderr
        assert json.loads(result.stdout)["incomplete_runs"] == [str(tail_lost)]

    def test_a_sealed_incomplete_recording_exits_2(self, policies, tmp_path):
        document = json.loads(SUCCEEDED.read_text())
        document["run"]["capture_completeness"] = "sealed_incomplete"
        sealed = tmp_path / "sealed-incomplete.json"
        sealed.write_text(json.dumps(document))
        result = replay(policies, "allow", sealed)
        assert result.returncode == 2, result.stderr
        assert json.loads(result.stdout)["incomplete_runs"] == [document["run"]["run_id"]]

    def test_an_incomplete_recording_is_not_hidden_by_never(self, policies):
        result = replay(policies, "allow", GOLDEN / "recordings/capture-gap.json", extra=("--fail-on", "never"))
        assert result.returncode == 2, result.stderr

    @pytest.mark.parametrize(("content", "message"), [
        ('{"events": [' + "9" * 5000 + "]}", "is not valid JSON"),
        ('{"events": ' + "[" * 200_000 + "]" * 200_000 + "}", "nests JSON too deeply"),
    ], ids=["digit-limit", "deep-nesting"])
    def test_a_hostile_recording_file_exits_1_without_a_traceback(self, policies, tmp_path, content, message):
        path = tmp_path / "hostile.json"
        path.write_text(content)
        result = replay(policies, "allow", path)
        assert result.returncode == 1
        assert message in result.stderr and "Traceback" not in result.stderr

    @pytest.mark.parametrize(("arguments", "message"), [
        (("--format", "xml"), "--format must be json or markdown"),
        (("--fail-on", "sometimes"), "--fail-on must be blocked-success, any-block or never"),
        ((), "Provide --recording PATH or --api URL"),
        (("--api", "http://127.0.0.1:1"), "--api requires --project and --runs"),
        (("--api", "ftp://x", "--project", "p", "--runs", "all"), "--api must be an http or https URL"),
        (("--api", "http://127.0.0.1:1", "--project", "p", "--runs", "nope"),
         "--runs takes 'all' or comma-separated run ids"),
        (("--recording", str(SUCCEEDED), "--api", "http://127.0.0.1:1"), "Use either --recording or --api"),
        (("--recording", "/nonexistent.json"), "Cannot read /nonexistent.json"),
    ])
    def test_usage_errors_exit_1(self, policies, arguments, message):
        result = anvil("--baseline", str(policies["allow"]), "--proposed", str(policies["allow"]), *arguments)
        assert result.returncode == 1, result.stderr
        assert message in result.stderr

    def test_too_many_run_ids_exit_1(self, policies):
        ids = ",".join(f"00000000-0000-7000-8000-{index:012d}" for index in range(101))
        result = anvil("--baseline", str(policies["allow"]), "--proposed", str(policies["allow"]),
                       "--api", "http://127.0.0.1:1", "--project", "p", "--runs", ids)
        assert result.returncode == 1 and "at most 100 run ids" in result.stderr

    def test_an_invalid_policy_exits_1_naming_the_problem(self, policies, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text('{"schema_version": "1", "default": "deny", "rules": [{"id": "a", "effect": "deny",'
                       ' "match": {"tool": "*"}}]}')
        result = anvil("--baseline", str(policies["allow"]), "--proposed", str(bad),
                       "--recording", str(SUCCEEDED))
        assert result.returncode == 1
        assert f"{bad}: rules[0]: rule 'a' matches every call; set default instead" in result.stderr
        missing = anvil("--baseline", "/nonexistent-policy.json", "--proposed", str(bad))
        assert missing.returncode == 1 and "Cannot read /nonexistent-policy.json" in missing.stderr

    def test_an_unreachable_api_exits_3(self, policies):
        with socket.socket() as closed:
            closed.bind(("127.0.0.1", 0))
            port = closed.getsockname()[1]
        result = anvil("--baseline", str(policies["allow"]), "--proposed", str(policies["allow"]),
                       "--api", f"http://127.0.0.1:{port}", "--project", "p", "--runs", "all")
        assert result.returncode == 3 and "Cannot reach" in result.stderr

    def test_help_exits_0(self):
        result = anvil("--help")
        assert result.returncode == 0 and "--fail-on" in result.stdout

    @pytest.mark.parametrize("arguments, option", [
        (("policy", "replay", "--help"), "--fail-on"), (("--help",), "policy"),
    ])
    def test_piped_help_is_plain_text_under_github_actions(self, arguments, option):
        env = {k: v for k, v in os.environ.items() if k not in ("FORCE_COLOR", "PY_COLORS")}
        env["GITHUB_ACTIONS"] = "true"
        env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "server"), str(ROOT / "sdk/python")])
        result = subprocess.run(
            [sys.executable, "-m", "anvil_server.cli", *arguments],
            capture_output=True, text=True, env=env, timeout=60,
        )
        assert result.returncode == 0
        assert option in result.stdout and "\x1b" not in result.stdout


class StubApi:
    """A canned policy-replays endpoint that records what the CLI sends."""

    def __init__(self, pages: list[tuple[int, object]]):
        import http.server
        import threading

        self.pages, self.requests = list(pages), []
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 (http.server API)
                body = self.rfile.read(int(self.headers["Content-Length"]))
                stub.requests.append({"path": self.path, "body": json.loads(body),
                                      "authorization": self.headers.get("Authorization")})
                status, page = stub.pages.pop(0)
                data = page if isinstance(page, bytes) else json.dumps(page).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> str:
        self.thread.start()
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()


def _item(run_id: str, blocks: bool, error: str | None = None) -> dict:
    report = None if error else {"complete": True,
                                 "summary": {"unchanged": 0, "newly_blocked": int(blocks), "newly_allowed": 0,
                                             "newly_needs_approval": 0, "indeterminate": 0, "unevaluated": 0},
                                 "invocations": [], "unevaluated": []}
    return {"run_id": run_id, "execution_state": "succeeded", "capture_state": "sealed_complete",
            "blocks_successful_run": blocks, "report": report, "report_hash": None if error else "0" * 64,
            "error": error}


RUN_A, RUN_B = "00000000-0000-7000-8000-00000000000a", "00000000-0000-7000-8000-00000000000b"


class TestApi:
    def call(self, policies, base, *extra, proposed="deny-inventory"):
        return anvil("--baseline", str(policies["allow"]), "--proposed", str(policies[proposed]),
                     "--api", base + "/", "--project", "proj ect", *extra)

    def test_every_page_is_followed_with_the_same_body(self, policies, monkeypatch):
        monkeypatch.setenv("ANVIL_TOKEN", "anv_from_env")
        stub = StubApi([(200, {"items": [_item(RUN_B, True)], "next_cursor": "c1"}),
                        (200, {"items": [_item(RUN_A, False)], "next_cursor": None})])
        with stub as base:
            result = anvil("--baseline", str(policies["allow"]), "--proposed", str(policies["deny-inventory"]),
                           "--api", base + "/", "--project", "proj ect", "--runs", f"{RUN_B},{RUN_A},{RUN_B}",
                           "--execution-state", "succeeded", "--token", "anv_flag")
        assert result.returncode == 4, result.stderr
        assert [run["run_id"] for run in json.loads(result.stdout)["runs"]] == [RUN_B, RUN_A]
        first, second = stub.requests
        assert first["path"] == "/v1/projects/proj%20ect/policy-replays"
        assert first["authorization"] == "Bearer anv_flag"
        assert first["body"] == {"baseline": json.loads(policies["allow"].read_text()),
                                 "proposed": json.loads(policies["deny-inventory"].read_text()),
                                 "limit": 50, "run_ids": [RUN_A, RUN_B], "execution_state": "succeeded"}
        assert second["body"] == first["body"] | {"cursor": "c1"}

    def test_the_token_defaults_to_the_environment(self, policies, monkeypatch):
        stub = StubApi([(200, {"items": [], "next_cursor": None})])
        with stub as base:
            monkeypatch.setenv("ANVIL_TOKEN", "anv_env")
            from anvil_server.cli import main

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(["policy", "replay", "--baseline", str(policies["allow"]), "--proposed",
                             str(policies["allow"]), "--api", base, "--project", "p", "--runs", "all"])
        assert code == 0
        assert stub.requests[0]["authorization"] == "Bearer anv_env"
        assert "run_ids" not in stub.requests[0]["body"] and "execution_state" not in stub.requests[0]["body"]

    def test_an_unprojectable_run_from_the_api_exits_2(self, policies):
        with StubApi([(200, {"items": [_item(RUN_A, True, error="recording cannot be projected: x")],
                             "next_cursor": None})]) as base:
            result = self.call(policies, base, "--runs", "all")
        assert result.returncode == 2
        assert json.loads(result.stdout)["unprojectable_runs"] == [RUN_A]

    @pytest.mark.parametrize("complete", [False, None])
    def test_an_incomplete_report_from_the_api_exits_2(self, policies, complete):
        item = _item(RUN_A, False)
        if complete is None:
            del item["report"]["complete"]
        else:
            item["report"]["complete"] = complete
        with StubApi([(200, {"items": [item], "next_cursor": None})]) as base:
            result = self.call(policies, base, "--runs", "all", "--fail-on", "never")
        assert result.returncode == 2
        assert json.loads(result.stdout)["incomplete_runs"] == [RUN_A]

    def test_a_sealed_incomplete_run_from_the_api_exits_2(self, policies):
        item = _item(RUN_A, False) | {"capture_state": "sealed_incomplete"}
        with StubApi([(200, {"items": [item], "next_cursor": None})]) as base:
            result = self.call(policies, base, "--runs", "all", "--fail-on", "never")
        assert result.returncode == 2, result.stderr
        assert json.loads(result.stdout)["incomplete_runs"] == [RUN_A]

    @pytest.mark.parametrize(("status", "code"), [(400, 1), (404, 1), (401, 3), (403, 3), (500, 3)])
    def test_refusals_map_to_exit_codes(self, policies, status, code):
        problem = {"code": "x", "detail": f"detail {status}"}
        with StubApi([(status, problem)]) as base:
            result = self.call(policies, base, "--runs", "all")
        assert result.returncode == code
        expected = f"API returned {status} for POST /v1/projects/proj%20ect/policy-replays: detail {status}"
        assert expected in result.stderr

    @pytest.mark.parametrize(("pages", "message"), [
        ([(200, {"items": [], "next_cursor": "c"}), (200, {"items": [], "next_cursor": "c"})],
         "API returned a repeated or invalid pagination cursor"),
        ([(200, {"items": [], "next_cursor": 7})], "API returned a repeated or invalid pagination cursor"),
        ([(200, {"next_cursor": None})], "API returned a page without items"),
        ([(200, [])], "API returned a non-object response"),
        ([(200, b"not json")], "API returned invalid JSON"),
    ])
    def test_malformed_pages_exit_3(self, policies, pages, message):
        with StubApi(pages) as base:
            result = self.call(policies, base, "--runs", "all")
        assert result.returncode == 3 and message in result.stderr

    def test_the_page_loop_is_bounded(self, policies, monkeypatch):
        import anvil_server.cli as cli

        monkeypatch.setattr(cli, "MAX_REPLAY_PAGES", 2)
        with StubApi([(200, {"items": [], "next_cursor": "a"}), (200, {"items": [], "next_cursor": "b"})]) as base:
            result = self.call(policies, base, "--runs", "all")
        assert result.returncode == 3
        assert result.stderr == ("error: Run set exceeds 2 pages of 50 runs; select fewer runs with "
                                 "--execution-state or run ids\n")


class TestLocalRecordings:
    def test_states_come_from_the_recording(self, policies, tmp_path):
        events = json.loads(SUCCEEDED.read_text())["events"]
        bare = tmp_path / "bare.json"
        bare.write_text(json.dumps({"events": events}))
        labelled = tmp_path / "labelled.json"
        labelled.write_text(json.dumps({"run_id": "r-1", "execution_state": "failed", "events": events}))
        broken = tmp_path / "broken.json"
        broken.write_text(json.dumps({"events": events[1:]}))
        result = replay(policies, "deny-inventory", bare, labelled, broken)
        assert result.returncode == 2
        runs = json.loads(result.stdout)["runs"]
        assert [(run["run_id"], run["execution_state"], run["capture_state"]) for run in runs] == [
            (str(bare), "succeeded", None), ("r-1", "failed", None), (str(broken), None, None)]
        assert [run["blocks_successful_run"] for run in runs] == [True, False, False]
        assert json.loads(result.stdout)["blocked_successful_runs"] == [str(bare)]

    @pytest.mark.parametrize(("events", "problem"), [
        ([{"event_type": 5}], "event 1 has no event_id"),
        ([{"event_id": "e", "stream_id": "s", "sequence": "0", "type": "run.started"}],
         "event e has no integer sequence"),
        ([{"event_id": "e", "stream_id": "s", "sequence": 0, "type": "run.started", "payload": [1]}],
         "event e has a payload that is not an object"),
        ([{"event_id": "e", "stream_id": "s", "sequence": 0, "type": "run.started", "parent_event_ids": "p"}],
         "event e has parent_event_ids that is not an array"),
    ], ids=["no-event-id", "string-sequence", "list-payload", "string-parents"])
    def test_a_malformed_recording_exits_2_with_one_error_line(self, policies, tmp_path, events, problem):
        malformed = tmp_path / "malformed.json"
        malformed.write_text(json.dumps({"events": events}))
        result = replay(policies, "allow", SUCCEEDED, malformed)
        assert result.returncode == 2
        assert result.stdout == ""
        assert result.stderr == f"error: {malformed}: Recording cannot be projected: {problem}\n"

    def test_markdown_writes_a_lone_surrogate_as_its_escape(self, policies, tmp_path):
        document = json.loads(SUCCEEDED.read_text())
        document["run"]["run_id"], document["run"]["outcome"] = "\ud800", "\udfff"
        surrogate = tmp_path / "surrogate.json"
        surrogate.write_text(json.dumps(document))
        environment = {**os.environ, "PYTHONIOENCODING": "utf-8",
                       "PYTHONPATH": os.pathsep.join([str(ROOT / "server"), str(ROOT / "sdk/python")])}
        result = subprocess.run([sys.executable, "-m", "anvil_server.cli", "policy", "replay",
                                 "--baseline", str(policies["allow"]), "--proposed", str(policies["allow"]),
                                 "--recording", str(surrogate), "--format", "markdown"],
                                capture_output=True, env=environment, timeout=60)
        assert (result.returncode, result.stderr) == (0, b"")
        assert b"## Run `\\ud800` (`\\udfff`)\n" in result.stdout

    def test_the_conformance_capture_state_is_reported(self, policies):
        [run] = json.loads(replay(policies, "allow", SUCCEEDED).stdout)["runs"]
        assert run["capture_state"] == json.loads(SUCCEEDED.read_text())["run"]["capture_completeness"]


@pytest.mark.parametrize("forced, environment, expected", [
    (True, {}, None),                      # GITHUB_ACTIONS alone: follow the stream
    (True, {"FORCE_COLOR": "1"}, True),    # asked for by name: keep it
    (True, {"PY_COLORS": "1"}, True),
    (False, {}, False),                    # typer's own off switch is left alone
    (None, {}, None),
])
def test_help_styling_is_forced_only_when_asked_for_by_name(monkeypatch, forced, environment, expected):
    from typer import rich_utils

    from anvil_server.cli import _plain_help_off_a_terminal

    for name in ("FORCE_COLOR", "PY_COLORS"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", forced)
    _plain_help_off_a_terminal()
    assert rich_utils.FORCE_TERMINAL is expected
