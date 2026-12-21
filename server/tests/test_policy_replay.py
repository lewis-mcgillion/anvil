"""Offline policy evaluation over recordings (anvil_server.policy_replay)."""

from __future__ import annotations

import ast
import itertools
import json
import random
from pathlib import Path

import pytest

import anvil_server.policy_replay as policy_replay
import anvil_server.policy_rules as policy_rules
from anvil_server.playback import PlaybackError
from anvil_server.policy_replay import (CHANGES, EVALUATOR_VERSION, Call, Decision, argument_redactions,
                                        call_identity, change, decide, evaluate, matches, report_hash,
                                        resolve)
from anvil_server.policy_rules import Match, parse_policy
from openapi_schema import published_validator

ROOT = Path(__file__).resolve().parents[2]
CONFORMANCE = ROOT / "fixtures/conformance/v1"
GOLDEN = ROOT / "fixtures/policy-replay/v2"
V1_GOLDEN = ROOT / "fixtures/policy-replay/v1"
RECORDINGS = V1_GOLDEN / "recordings"   # inputs shared by every evaluator version
INDEX = json.loads((GOLDEN / "index.json").read_text())
BASELINE = parse_policy((GOLDEN / INDEX["baseline"]).read_bytes())
PROPOSED = parse_policy((GOLDEN / INDEX["proposed"]).read_bytes())


def recording(fixture: str) -> list[dict]:
    return json.loads((CONFORMANCE / f"{fixture}.json").read_text())["events"]


def policy(*rules: dict, default: str = "deny"):
    return parse_policy(json.dumps({"schema_version": "1", "default": default, "rules": list(rules)}))


def rule(rule_id: str, effect: str, **match: object) -> dict:
    return {"id": rule_id, "effect": effect, "match": match}


class TestGoldenReports:
    def test_every_conformance_fixture_has_a_golden_entry(self):
        published = json.loads((CONFORMANCE / "manifest.json").read_text())["fixtures"]
        assert [entry["fixture"] for entry in INDEX["reports"]] == [entry["id"] for entry in published]
        assert INDEX["evaluator_version"] == EVALUATOR_VERSION

    @pytest.mark.parametrize("entry", [entry for entry in INDEX["reports"] if "file" in entry],
                             ids=lambda entry: entry["fixture"])
    def test_the_report_and_its_hash_are_repeatable(self, entry: dict):
        report = evaluate(recording(entry["fixture"]), BASELINE, PROPOSED)
        assert report == json.loads((GOLDEN / entry["file"]).read_text())
        assert report_hash(report) == entry["sha256"]
        assert report_hash(evaluate(recording(entry["fixture"]), BASELINE, PROPOSED)) == entry["sha256"]

    @pytest.mark.parametrize("entry", [entry for entry in INDEX["reports"] if "error" in entry],
                             ids=lambda entry: entry["fixture"])
    def test_an_unprojectable_recording_is_refused(self, entry: dict):
        with pytest.raises(PlaybackError) as error:
            evaluate(recording(entry["fixture"]), BASELINE, PROPOSED)
        assert type(error.value).__name__ == entry["error"]

    @pytest.mark.parametrize("entry", INDEX["cases"], ids=lambda entry: entry["case"])
    def test_the_fail_closed_cases_are_repeatable(self, entry: dict):
        events = json.loads((GOLDEN / entry["recording"]).read_text())["events"]
        report = evaluate(events, BASELINE, PROPOSED)
        assert report == json.loads((GOLDEN / entry["file"]).read_text())
        assert report_hash(report) == entry["sha256"]

    @pytest.mark.parametrize("file", [entry["file"] for entry in INDEX["reports"] + INDEX["cases"] if "file" in entry])
    def test_every_golden_report_matches_the_published_schema(self, file: str):
        report = json.loads((GOLDEN / file).read_text())
        assert [error.message for error in published_validator("PolicyReport").iter_errors(report)] == []

    @pytest.mark.parametrize("file", sorted(path.name for path in (V1_GOLDEN / "reports").iterdir()))
    def test_an_evaluator_version_1_report_still_matches_the_published_schema(self, file: str):
        report = json.loads((V1_GOLDEN / "reports" / file).read_text())
        assert report["evaluator_version"] == "1"
        assert [error.message for error in published_validator("PolicyReport").iter_errors(report)] == []

    @pytest.mark.parametrize("version", ["1", EVALUATOR_VERSION])
    def test_a_page_of_any_published_evaluator_version_matches_the_published_schema(self, version: str):
        page = {"evaluator_version": version, "baseline_policy_hash": "a" * 64, "proposed_policy_hash": "b" * 64,
                "items": [], "next_cursor": None}
        assert [error.message for error in published_validator("PolicyReplayPage").iter_errors(page)] == []

    def test_an_unevaluated_entry_may_name_no_tool(self):
        report = json.loads((GOLDEN / "reports/ambiguous-resolution.json").read_text())
        report["unevaluated"][0]["tool_name"] = None
        del report["unevaluated"][1]["tool_name"]
        assert [error.message for error in published_validator("PolicyReport").iter_errors(report)] == []

    def test_the_fail_closed_cases_cover_every_fail_closed_path(self):
        reports = {entry["case"]: json.loads((GOLDEN / entry["file"]).read_text()) for entry in INDEX["cases"]}
        calls = [call for report in reports.values() for call in report["invocations"]]
        assert any(call["tool"] == "[REDACTED]" and call["proposed"]["indeterminate"] for call in calls)
        assert any(call["proposed"]["indeterminate"] and call["proposed"]["rule_id"] for call in calls)
        assert any(call["mcp_server"] for call in calls)
        reasons = {item["reason"] for report in reports.values() for item in report["unevaluated"]}
        assert reasons == {"capture gap", "tool.completed without a matching request",
                           "tool.completed for an already resolved request",
                           "tool.completed names a different tool from its request"}
        ended = {case: report for case, report in reports.items() if case != "missing-terminal"}
        assert all(report["complete"] is not bool(report["unevaluated"]) for report in ended.values())
        assert reports["missing-terminal"]["complete"] is False and reports["missing-terminal"]["unevaluated"] == []
        [empty] = reports["empty-argument"]["invocations"]
        assert empty["proposed"] == {"effect": "deny", "rule_id": "no-raw-shell", "indeterminate": False}

    def test_the_goldens_cover_every_kind_of_change(self):
        seen = set()
        for entry in INDEX["reports"]:
            if "file" in entry:
                seen |= {item["change"] for item in json.loads((GOLDEN / entry["file"]).read_text())["invocations"]}
        assert seen == set(CHANGES)

    def test_ingestion_order_does_not_change_the_report(self):
        events = recording("parallel-calls")
        expected = report_hash(evaluate(events, BASELINE, PROPOSED))
        rng = random.Random(352)
        for _ in range(10):
            shuffled = events[:]
            rng.shuffle(shuffled)
            assert report_hash(evaluate(shuffled, BASELINE, PROPOSED)) == expected

    def test_the_report_names_the_inputs(self):
        report = evaluate(recording("errors"), BASELINE, PROPOSED)
        assert report["baseline_policy_hash"] != report["proposed_policy_hash"]
        assert report["baseline_policy_hash"] == policy_replay.policy_hash(BASELINE)
        assert report["run_id"] == recording("errors")[0]["run_id"]


class TestPlaybackOnly:
    """Evaluation reads the recording and nothing else: no jobs, no broker, no execution."""

    def test_the_module_imports_only_pure_dependencies(self):
        tree = ast.parse(Path(policy_replay.__file__).read_text())
        internal = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.level}
        external = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and not node.level}
        external |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        assert internal == {"canonical", "playback", "policy_rules"}
        forbidden = ("anvil_server", "sqlalchemy", "asyncpg", "httpx", "subprocess", "socket", "os", "grpc")
        assert not [name for name in external if name.split(".")[0] in forbidden]

    def test_evaluation_creates_no_jobs_and_calls_no_broker(self, monkeypatch):
        import anvil_server.broker_policy as broker_policy
        from anvil_server.jobs import JobQueue

        def forbidden(*_args, **_kwargs):
            raise AssertionError("policy evaluation reached a job queue or the broker")

        for name in ("create", "acquire_kind", "acquire_job", "complete"):
            monkeypatch.setattr(JobQueue, name, forbidden)
        for name in dir(broker_policy):
            if callable(getattr(broker_policy, name)) and not name.startswith("__"):
                monkeypatch.setattr(broker_policy, name, forbidden)
        for entry in INDEX["reports"]:
            if "file" in entry:
                evaluate(recording(entry["fixture"]), BASELINE, PROPOSED)


class TestPrecedence:
    POLICY = policy(rule("deny-rm", "deny", tool="Bash", arguments=[{"pointer": "/command", "glob": "rm *"}]),
                    rule("ask-bash", "ask", tool="Bash"),
                    rule("allow-reads", "allow", tool="Read*"),
                    rule("deny-github-writes", "deny", mcp_server="github", tool="create_*"),
                    rule("allow-github", "allow", mcp_server="github"),
                    default="deny")

    @pytest.mark.parametrize(("tool", "server", "arguments", "decision"), [
        ("Bash", None, {"command": "rm -rf /"}, Decision("deny", "deny-rm")),
        ("Bash", None, {"command": "ls"}, Decision("ask", "ask-bash")),
        ("Bash", None, {"command": ["rm", "x"]}, Decision("ask", "ask-bash")),
        ("Bash", None, {}, Decision("ask", "ask-bash")),
        ("Bash", None, None, Decision("ask", "ask-bash")),
        ("ReadFile", None, {}, Decision("allow", "allow-reads")),
        ("create_issue", "github", {}, Decision("deny", "deny-github-writes")),
        ("create_issue", None, {}, Decision("deny", None)),
        ("get_issue", "github", {}, Decision("allow", "allow-github")),
        ("get_issue", "gitlab", {}, Decision("deny", None)),
        ("Write", None, {}, Decision("deny", None)),
        (None, None, {}, Decision("deny", None, indeterminate=True)),
    ])
    def test_the_first_matching_rule_decides(self, tool, server, arguments, decision):
        assert decide(self.POLICY, Call(tool, server, arguments)) == decision

    def test_the_default_applies_only_when_nothing_matches(self):
        for default in ("allow", "ask", "deny"):
            permissive = policy(rule("r", "deny", tool="Bash"), default=default)
            assert decide(permissive, Call("Read", None, {})) == Decision(default, None)
            assert decide(permissive, Call("Bash", None, {})) == Decision("deny", "r")

    def test_order_not_specificity_decides(self):
        broad_first = policy(rule("broad", "allow", tool="*e*", arguments=[{"pointer": "", "glob": "*"}]),
                             rule("narrow", "deny", tool="Read"))
        assert decide(broad_first, Call("Read", None, "x")) == Decision("allow", "broad")


class TestFailingClosed:
    SECRET = policy(rule("deny-secrets", "deny", tool="Read", arguments=[{"pointer": "/path", "glob": "*.env"}]),
                    rule("allow-read", "allow", tool="Read"), default="ask")

    @pytest.mark.parametrize("redacted", ["/path", "", "/path/deeper"])
    def test_a_decision_hinging_on_a_redacted_argument_denies(self, redacted):
        call = Call("Read", None, {"path": "[REDACTED]"}, (redacted,))
        assert decide(self.SECRET, call) == Decision("deny", "deny-secrets", indeterminate=True)

    def test_an_unrelated_redaction_does_not_matter(self):
        call = Call("Read", None, {"path": "notes.md", "token": "[REDACTED]"}, ("/token", "/pathology"))
        assert decide(self.SECRET, call) == Decision("allow", "allow-read")

    def test_a_rule_already_ruled_out_is_not_indeterminate(self):
        call = Call("Write", None, {"path": "[REDACTED]"}, ("/path",))
        assert decide(self.SECRET, call) == Decision("ask", None)

    def test_three_valued_matching(self):
        call = Call("Read", None, {"a": "x", "b": "[REDACTED]"}, ("/b",))
        known = {"pointer": "/a", "glob": "x"}
        hidden = {"pointer": "/b", "glob": "*"}
        assert matches(call, Match.model_validate_json(json.dumps({"arguments": [known]}))) is True
        assert matches(call, Match.model_validate_json(json.dumps({"arguments": [hidden]}))) is None
        assert matches(call, Match.model_validate_json(json.dumps({"arguments": [known, hidden]}))) is None
        assert matches(call, Match.model_validate_json(json.dumps({"tool": "Write", "arguments": [hidden]}))) is False
        assert matches(call, Match.model_validate_json(json.dumps({"arguments": [{"pointer": "/a", "glob": "y"}, hidden]}))) is False

    def test_a_redacted_recording_denies_end_to_end(self):
        events = [dict(event) for event in recording("errors")]
        for event in events:
            if event["type"] == "tool.requested":
                event["payload"] = event["payload"] | {"arguments": {"amount": "[REDACTED]"},
                                                       "redactions": ["/arguments/amount"]}
        proposed = policy(rule("big", "deny", tool="payments.*", arguments=[{"pointer": "/amount", "glob": "1*"}]),
                          default="allow")
        [item] = evaluate(events, proposed, proposed)["invocations"]
        assert item["proposed"] == {"effect": "deny", "rule_id": "big", "indeterminate": True}


class TestChanges:
    @pytest.mark.parametrize(("before", "after"), itertools.product(("allow", "ask", "deny"), repeat=2))
    def test_every_pair_of_effects(self, before, after):
        expected = "unchanged" if before == after else {
            "deny": "newly_blocked", "allow": "newly_allowed", "ask": "newly_needs_approval"}[after]
        assert change(Decision(before, None), Decision(after, "r")) == expected


class TestRecordedCalls:
    @pytest.mark.parametrize(("name", "identity"), [
        ("Bash", ("Bash", None)),
        ("mcp__github__get_issue", ("get_issue", "github")),
        ("mcp__github__get__nested", ("get__nested", "github")),
        ("mcp____get_issue", ("mcp____get_issue", None)),
        ("mcp__github__", ("mcp__github__", None)),
        ("mcp__github", ("mcp__github", None)),
        ("xmcp__github__get", ("xmcp__github__get", None)),
        ("", (None, None)), (None, (None, None)), (7, (None, None)),
    ])
    def test_mcp_tools_are_named_by_convention(self, name, identity):
        assert call_identity(name) == identity

    @pytest.mark.parametrize(("pointer", "expected"), [
        ("", {"a": [1, {"b": "x"}], "c/d": "slash", "e~f": "tilde", "": "empty"}),
        ("/a/1/b", "x"), ("/a/0", 1), ("/c~1d", "slash"), ("/e~0f", "tilde"), ("/", "empty"),
        ("/a/2", "MISSING"), ("/a/01", "MISSING"), ("/a/-", "MISSING"), ("/a/b", "MISSING"),
        ("/missing", "MISSING"), ("/a/1/b/c", "MISSING"), ("/a/1/missing/deeper", "MISSING"),
        ("/a/²", "MISSING"),
    ])
    def test_pointers_resolve_per_rfc_6901(self, pointer, expected):
        document = {"a": [1, {"b": "x"}], "c/d": "slash", "e~f": "tilde", "": "empty"}
        value = resolve(document, pointer)
        assert ("MISSING" if value is policy_replay._MISSING else value) == expected

    def test_redactions_are_read_relative_to_the_arguments(self):
        assert argument_redactions(["/arguments/token", {"path": "/arguments", "reason": "x"},
                                    "/result/secret", "/argumentsx", {"reason": "no path"}, 7]) == ("/token", "")
        assert argument_redactions(None) == ()
        assert argument_redactions({"path": "/arguments"}) == ()


class TestRunsAndRendering:
    def test_run_item_reports_or_explains(self):
        item = policy_replay.run_item("r", "succeeded", "sealed_complete", recording("errors"), BASELINE, PROPOSED)
        report = evaluate(recording("errors"), BASELINE, PROPOSED)
        assert item == {"run_id": "r", "execution_state": "succeeded", "capture_state": "sealed_complete",
                        "blocks_successful_run": True, "report": report, "report_hash": report_hash(report),
                        "error": None}
        failed = policy_replay.run_item("r", "failed", None, recording("errors"), BASELINE, PROPOSED)
        assert failed["blocks_successful_run"] is False
        unchanged = policy_replay.run_item("r", "succeeded", None, recording("retries"), BASELINE, PROPOSED)
        assert unchanged["blocks_successful_run"] is False
        broken = policy_replay.run_item("r", "succeeded", None, recording("missing-events"), BASELINE, PROPOSED)
        assert broken == {"run_id": "r", "execution_state": "succeeded", "capture_state": None,
                          "blocks_successful_run": False, "report": None, "report_hash": None,
                          "error": "recording cannot be projected: Stream 00000000-0000-7000-8000-000000000402 "
                                   "has a sequence gap"}

    def test_a_recording_with_no_canonical_form_is_unprojectable_not_fatal(self):
        from anvil_server.canonical import NO_CANONICAL_FORM

        events = recording("parallel-calls")
        events[1]["payload"]["arguments"]["sku"] = 2**60  # past +/-(2^53 - 1): no canonical hash
        item = policy_replay.run_item("huge", "succeeded", "sealed_complete", events, BASELINE, PROPOSED)
        assert item == {"run_id": "huge", "execution_state": "succeeded", "capture_state": "sealed_complete",
                        "blocks_successful_run": False, "report": None, "report_hash": None,
                        "error": "recording cannot be projected: " + NO_CANONICAL_FORM}
        assert str(2**60) not in item["error"]
        fine = policy_replay.run_item("errors", "succeeded", None, recording("errors"), BASELINE, PROPOSED)
        result = policy_replay.combine([item, fine], BASELINE, PROPOSED)
        assert result["unprojectable_runs"] == ["huge"]
        assert result["blocked_successful_runs"] == ["errors"]
        assert result["incomplete_runs"] == []
        assert f"Not evaluated: `recording cannot be projected: {NO_CANONICAL_FORM}`" in \
            policy_replay.render_markdown(result)

    def test_a_string_with_no_canonical_form_is_unprojectable_too(self):
        events = recording("parallel-calls")
        events[1]["payload"]["arguments"]["sku"] = "\ud800"  # an unpaired surrogate has no canonical form
        item = policy_replay.run_item("surrogate", "succeeded", None, events, BASELINE, PROPOSED)
        assert item["report"] is None and item["error"].startswith("recording cannot be projected: ")

    def test_combine_totals_and_lists(self):
        items = [policy_replay.run_item(name, "succeeded", None, recording(name), BASELINE, PROPOSED)
                 for name in ("errors", "parallel-calls", "missing-events", "retries")]
        result = policy_replay.combine(items, BASELINE, PROPOSED)
        assert result == {"evaluator_version": "2",
                          "baseline_policy_hash": policy_replay.policy_hash(BASELINE),
                          "proposed_policy_hash": policy_replay.policy_hash(PROPOSED),
                          "summary": {"unchanged": 1, "newly_blocked": 1, "newly_allowed": 2,
                                      "newly_needs_approval": 1, "indeterminate": 0, "unevaluated": 0},
                          "blocked_successful_runs": ["errors"], "unprojectable_runs": ["missing-events"],
                          "incomplete_runs": [], "runs": items}

    def test_combine_lists_incomplete_runs_and_totals_what_was_not_decided(self):
        items = [policy_replay.run_item(entry["case"], "succeeded", None,
                                        json.loads((GOLDEN / entry["recording"]).read_text())["events"],
                                        BASELINE, PROPOSED) for entry in INDEX["cases"]]
        result = policy_replay.combine(items, BASELINE, PROPOSED)
        assert result["incomplete_runs"] == ["unmatched-completion", "capture-gap", "ambiguous-resolution",
                                             "missing-terminal"]
        assert result["summary"]["unevaluated"] == 4
        assert result["summary"]["indeterminate"] == 3

    def test_markdown(self):
        items = [policy_replay.run_item(name, state, None, recording(name), BASELINE, PROPOSED)
                 for name, state in (("errors", "succeeded"), ("missing-events", None), ("streaming", "succeeded"))]
        markdown = policy_replay.render_markdown(policy_replay.combine(items, BASELINE, PROPOSED))
        baseline, proposed = policy_replay.policy_hash(BASELINE), policy_replay.policy_hash(PROPOSED)
        assert markdown == "\n".join([
            "# Policy replay", "",
            f"Evaluator version 2. Baseline `{baseline[:12]}`, proposed `{proposed[:12]}`.", "",
            "| Change | Calls |", "|---|---|",
            "| unchanged | 0 |", "| newly_blocked | 1 |", "| newly_allowed | 0 |", "| newly_needs_approval | 0 |",
            "| indeterminate | 0 |", "| unevaluated | 0 |", "",
            "**Would block previously successful runs:** `errors`", "",
            "## Run `errors` (`succeeded`)", "",
            "| Tool | MCP server | Baseline | Proposed | Change |", "|---|---|---|---|---|",
            "| `payments.charge` | — | allow (default) | deny (no-payments) | newly_blocked |", "",
            "## Run `missing-events` (—)", "",
            "Not evaluated: `recording cannot be projected: Stream 00000000-0000-7000-8000-000000000402 has a "
            "sequence gap`", "",
            "## Run `streaming` (`succeeded`)", "", "No decision changes.", ""])

    def test_markdown_says_what_could_not_be_evaluated(self):
        events = json.loads((RECORDINGS / "unmatched-completion.json").read_text())["events"]
        item = policy_replay.run_item("gap", "succeeded", None, events, BASELINE, PROPOSED)
        lines = policy_replay.render_markdown(policy_replay.combine([item], BASELINE, PROPOSED)).splitlines()
        assert "**Incomplete recordings, decisions unknown:** `gap`" in lines
        assert "Incomplete: 1 tool event could not be evaluated." in lines
        assert f"- `{events[1]['event_id']}`: `tool.completed without a matching request`" in lines
        assert "No decision changes." not in lines

    def test_markdown_names_the_tool_an_ambiguous_resolution_recorded(self):
        events = json.loads((RECORDINGS / "ambiguous-resolution.json").read_text())["events"]
        item = policy_replay.run_item("twice", "succeeded", None, events, BASELINE, PROPOSED)
        item["report"]["unevaluated"].append({"event_id": "e|1", "reason": "tool.failed for an already resolved "
                                              "request", "tool_name": None})
        lines = policy_replay.render_markdown(policy_replay.combine([item], BASELINE, PROPOSED)).splitlines()
        assert ("- `00000000-0000-7000-8000-000000003604`: `tool.completed for an already resolved request` "
                "(recorded tool `payments.refund`)") in lines
        assert ("- `00000000-0000-7000-8000-000000003606`: `tool.completed names a different tool from its "
                "request` (recorded tool `payments.refund`)") in lines
        assert "- `e|1`: `tool.failed for an already resolved request`" in lines

    def test_markdown_marks_indeterminate_decisions_and_escapes_cells(self):
        report = {"invocations": [{"tool": "a|b\\c\nd", "mcp_server": "srv", "change": "newly_blocked",
                                   "baseline": {"effect": "allow", "rule_id": None, "indeterminate": False},
                                   "proposed": {"effect": "deny", "rule_id": "r", "indeterminate": True}}]}
        result = {"evaluator_version": "1", "baseline_policy_hash": "a" * 64, "proposed_policy_hash": "b" * 64,
                  "summary": {}, "blocked_successful_runs": [], "runs": [
                      {"run_id": "x", "execution_state": "failed", "error": None, "report": report}]}
        lines = policy_replay.render_markdown(result).splitlines()
        assert "| `a\\|b\\c d` | `srv` | allow (default) | deny (r) indeterminate | newly_blocked |" in lines
        report["invocations"][0]["tool"] = ""
        assert "| ` ` | `srv` | allow (default) | deny (r) indeterminate | newly_blocked |" in \
            policy_replay.render_markdown(result).splitlines()
        assert not any(line.startswith("**Would block") for line in lines)

    @pytest.mark.parametrize(("value", "span"), [
        ("x` [click](https://evil) `y\r| z", "``x` [click](https://evil) `y | z``"),
        ("a`b\\c", "``a`b\\c``"),
        ("``", "``` `` ```"),
        ("` ", "`` `  ``"),
        (" a ", "`  a  `"),
        ("a\r\nb\x0bc\x0cd\x1ce\x85f\u2028g\u2029h", "`a  b c d e f g h`"),
        ("\ud800", "`\\ud800`"),
        ("*a* <b> &amp; [c]: d", "`*a* <b> &amp; [c]: d`"),
    ], ids=["issue-cell", "issue-tool", "backtick-run", "edge-backtick", "edge-spaces", "line-breaks",
            "lone-surrogate", "punctuation"])
    def test_markdown_renders_recorded_text_inertly(self, value, span):
        """Recorded text sits in a code span it cannot close, on a line it cannot break, in a cell it cannot split."""
        report = {"invocations": [{"tool": value, "mcp_server": value, "change": "newly_blocked",
                                   "baseline": {"effect": "allow", "rule_id": None, "indeterminate": False},
                                   "proposed": {"effect": "deny", "rule_id": "r", "indeterminate": False}}],
                  "unevaluated": [{"event_id": value, "reason": value, "tool_name": value}]}
        result = {"evaluator_version": "2", "baseline_policy_hash": "a" * 64, "proposed_policy_hash": "b" * 64,
                  "summary": {}, "blocked_successful_runs": [value], "incomplete_runs": [value], "runs": [
                      {"run_id": value, "execution_state": value, "error": None, "report": report},
                      {"run_id": value, "execution_state": None, "error": value, "report": None}]}
        markdown = policy_replay.render_markdown(result)
        markdown.encode()
        cell = span.replace("|", "\\|")
        assert markdown.split("\n")[7:] == [
            f"**Would block previously successful runs:** {span}", "",
            f"**Incomplete recordings, decisions unknown:** {span}", "",
            f"## Run {span} ({span})", "",
            "Incomplete: 1 tool event could not be evaluated.", "",
            f"- {span}: {span} (recorded tool {span})", "",
            "| Tool | MCP server | Baseline | Proposed | Change |", "|---|---|---|---|---|",
            f"| {cell} | {cell} | allow (default) | deny (r) | newly_blocked |", "",
            f"## Run {span} (—)", "", f"Not evaluated: {span}", ""]


class TestStrictBody:
    def test_duplicate_keys_and_non_finite_numbers_are_refused(self):
        from anvil_server.policy_replay_routes import _strict_json
        from anvil_server.policy_rules import PolicyError

        assert _strict_json(b'{"a": {"b": [1, {"c": 2}]}}') == {"a": {"b": [1, {"c": 2}]}}
        with pytest.raises(PolicyError, match="^a: duplicate key 'c' in a JSON object$"):
            _strict_json(b'{"a": {"c": 1, "b": 0, "c": 2}}')
        with pytest.raises(PolicyError, match="^proposed: duplicate key 'id' in a JSON object$"):
            _strict_json(b'{"baseline": {"rules": [{"id": 1}]}, "proposed": {"rules": [[{"id": 1, "id": 2}]]}}')
        with pytest.raises(PolicyError, match="^duplicate key 'a' in a JSON object$"):
            _strict_json(b'{"a": {"c": 1, "c": 2}, "a": 0}')
        with pytest.raises(PolicyError, match="^NaN is not valid JSON$"):
            _strict_json(b'{"a": NaN}')

    def test_the_duplicate_key_check_is_linear(self):
        from anvil_server.policy_replay_routes import _strict_json
        from linear_time import assert_linear_time

        def wide(length):
            # Each value is an object of its own, as a policy's rules are.
            return ("{" + ",".join(f'"k{index}":[]' for index in range(length // 10)) + "}").encode()

        assert len(_strict_json(wide(1_000_000))) == 100_000
        # Parsing alone grows the same dicts, so it cancels the cache's share of the ratio.
        assert_linear_time(_strict_json, wide, reference=json.loads)

    def test_deep_nesting_is_a_policy_error_not_a_crash(self):
        from anvil_server.policy_replay_routes import _strict_json
        from anvil_server.policy_rules import PolicyError

        with pytest.raises(PolicyError, match="^request nests JSON too deeply$"):
            _strict_json(b'{"baseline": ' + b"[" * 200_000 + b"]" * 200_000 + b"}")

    def test_an_integer_past_the_digit_limit_is_a_policy_error(self):
        from anvil_server.policy_replay_routes import _strict_json
        from anvil_server.policy_rules import PolicyError

        with pytest.raises(PolicyError, match="^invalid JSON: "):
            _strict_json(b'{"limit": ' + b"9" * 5000 + b"}")

    def test_malformed_json_is_a_policy_error(self):
        from anvil_server.policy_replay_routes import _strict_json
        from anvil_server.policy_rules import PolicyError

        for body in (b'{"a": ', b"\xff", b""):
            with pytest.raises(PolicyError):
                _strict_json(body)

    def test_policy_problems_are_explained(self):
        from types import SimpleNamespace

        from anvil_server.policy_replay_routes import _explained

        request = SimpleNamespace(state=SimpleNamespace(request_id="req"))
        response = _explained(request, ValueError("x" * 2000))
        body = json.loads(response.body)
        assert response.status_code == 400
        assert body["code"] == "invalid_request" and body["detail"] == "x" * 1000
        assert body["request_id"] == "req"


def _event(sequence: int, event_type: str, payload: dict, *, invocation_id: str | None = None,
           parents: tuple[str, ...] = ()) -> dict:
    event = {"schema_version": "1", "event_id": f"00000000-0000-7000-8000-{sequence:012d}",
             "run_id": "00000000-0000-7000-8000-000000009000",
             "stream_id": "00000000-0000-7000-8000-000000009001", "sequence": sequence,
             "type": event_type, "occurred_at": f"2026-01-01T00:00:00.{sequence:03d}Z",
             "trace_id": "0" * 32, "span_id": f"{sequence:016d}", "parent_event_ids": list(parents),
             "payload": payload}
    if invocation_id is not None:
        event["invocation_id"] = invocation_id
    return event


NO_REFUNDS = policy(rule("no-refunds", "deny", tool="payments.refund"), default="allow")
ALLOW_ALL = policy(default="allow")


class TestRedactedToolNames:
    """A tool name the capture policy hid identifies nothing, so the call is denied as indeterminate."""

    INDETERMINATE = {"effect": "deny", "rule_id": None, "indeterminate": True}

    @pytest.mark.parametrize(("name", "redactions"), [
        ("[REDACTED]", ["/tool_name"]),
        ("[REDACTED]", []),
        ("payments.[REDACTED]", []),
        ("payments.refund", ["/tool_name"]),
        ("payments.refund", [{"path": "/tool_name", "reason": "deny"}]),
        ("mcp__[REDACTED]__refund", []),
    ])
    def test_a_hidden_tool_name_denies_as_indeterminate(self, name, redactions):
        events = [_event(1, "run.started", {}),
                  _event(2, "tool.requested", {"tool_name": name, "arguments": {}, "redactions": redactions},
                         invocation_id="i1"),
                  _event(3, "tool.completed", {"tool_name": name, "result": {}}, invocation_id="i1"),
                  _event(4, "run.completed", {})]
        [item] = evaluate(events, ALLOW_ALL, NO_REFUNDS)["invocations"]
        assert item["baseline"] == self.INDETERMINATE
        assert item["proposed"] == self.INDETERMINATE
        assert item["change"] == "unchanged"

    def test_a_redacted_identity_never_reaches_the_default(self):
        call = Call("[REDACTED]", None, {}, identity_redacted=True)
        assert decide(ALLOW_ALL, call) == Decision("deny", None, indeterminate=True)

    def test_an_unrelated_payload_redaction_leaves_the_name_known(self):
        events = [_event(1, "run.started", {}),
                  _event(2, "tool.requested", {"tool_name": "payments.refund", "arguments": {},
                                               "redactions": ["/tool_names", "/arguments/token"]},
                         invocation_id="i1"),
                  _event(3, "tool.completed", {"result": {}}, invocation_id="i1"),
                  _event(4, "run.completed", {})]
        [item] = evaluate(events, ALLOW_ALL, NO_REFUNDS)["invocations"]
        assert item["proposed"] == {"effect": "deny", "rule_id": "no-refunds", "indeterminate": False}

    def test_a_whole_payload_redaction_hides_the_name_and_the_arguments(self):
        assert argument_redactions([""]) == ("",)
        events = [_event(1, "run.started", {}),
                  _event(2, "tool.requested", {"tool_name": "payments.refund", "arguments": {}, "redactions": [""]},
                         invocation_id="i1"),
                  _event(3, "tool.completed", {"result": {}}, invocation_id="i1"),
                  _event(4, "run.completed", {})]
        [item] = evaluate(events, ALLOW_ALL, NO_REFUNDS)["invocations"]
        assert item["proposed"] == self.INDETERMINATE


class TestUnevaluatedActivity:
    """Tool activity the projection could not tie to a request is reported, never dropped."""

    def test_a_completion_without_a_request_makes_the_report_incomplete(self):
        events = [_event(1, "run.started", {}),
                  _event(2, "tool.completed", {"tool_name": "payments.refund", "result": {}}, invocation_id="i1"),
                  _event(3, "run.completed", {})]
        report = evaluate(events, ALLOW_ALL, NO_REFUNDS)
        assert report["complete"] is False
        assert report["unevaluated"] == [{"event_id": events[1]["event_id"],
                                          "reason": "tool.completed without a matching request"}]
        assert report["summary"]["unevaluated"] == 1
        assert report["invocations"] == []

    def test_a_failure_without_a_request_makes_the_report_incomplete(self):
        events = [_event(1, "run.started", {}),
                  _event(2, "tool.failed", {"error": {"code": "x"}}, invocation_id="i1"),
                  _event(3, "run.failed", {})]
        report = evaluate(events, ALLOW_ALL, NO_REFUNDS)
        assert report["complete"] is False
        assert [entry["reason"] for entry in report["unevaluated"]] == ["tool.failed without a matching request"]

    def test_a_capture_gap_makes_the_report_incomplete(self):
        events = [_event(1, "run.started", {}),
                  _event(2, "capture.gap", {"reason": "buffer_overflow", "dropped_events": 3}),
                  _event(3, "run.completed", {})]
        report = evaluate(events, ALLOW_ALL, NO_REFUNDS)
        assert report["complete"] is False
        assert report["unevaluated"] == [{"event_id": events[1]["event_id"], "reason": "capture gap"}]
        assert report["summary"]["unevaluated"] == 1

    def test_an_unknown_event_type_makes_the_report_incomplete(self):
        events = [_event(1, "run.started", {}),
                  _event(2, "tool.retried", {"tool_name": "payments.refund"}, invocation_id="i1"),
                  _event(3, "run.completed", {})]
        report = evaluate(events, ALLOW_ALL, NO_REFUNDS)
        assert report["complete"] is False
        assert [entry["reason"] for entry in report["unevaluated"]] == ["unknown event type tool.retried"]

    def test_model_and_unsafe_blockers_do_not_hide_tool_activity(self):
        events = [_event(1, "run.started", {}),
                  _event(2, "model.chunk", {"chunk": "x", "chunk_index": 0}, invocation_id="m1"),
                  _event(3, "tool.requested", {"tool_name": "Read", "arguments": {}, "replay_safe": False},
                         invocation_id="i1"),
                  _event(4, "model.requested", {"model": "m"}, invocation_id="m2"),
                  _event(5, "run.completed", {})]
        report = evaluate(events, ALLOW_ALL, NO_REFUNDS)
        assert report["complete"] is True
        assert report["unevaluated"] == []
        assert len(report["invocations"]) == 1

    def test_the_summary_counts_indeterminate_calls(self):
        events = [_event(1, "run.started", {}),
                  _event(2, "tool.requested", {"tool_name": "[REDACTED]", "arguments": {}}, invocation_id="i1"),
                  _event(3, "tool.completed", {"result": {}}, invocation_id="i1"),
                  _event(4, "tool.requested", {"tool_name": "Read", "arguments": {}}, invocation_id="i2"),
                  _event(5, "tool.completed", {"result": {}}, invocation_id="i2"),
                  _event(6, "run.completed", {})]
        summary = evaluate(events, ALLOW_ALL, NO_REFUNDS)["summary"]
        assert summary == {"unchanged": 2, "newly_blocked": 0, "newly_allowed": 0, "newly_needs_approval": 0,
                           "indeterminate": 1, "unevaluated": 0}

    def test_a_complete_recording_says_so(self):
        report = evaluate(recording("errors"), BASELINE, PROPOSED)
        assert report["complete"] is True
        assert report["unevaluated"] == []


class TestAmbiguousResolutions:
    """A resolution that cannot be tied to exactly one request of the same tool is reported, never folded in."""

    def _report(self, *resolutions: tuple[str, dict]) -> tuple[list[dict], dict]:
        events = [_event(1, "run.started", {}),
                  _event(2, "tool.requested", {"tool_name": "Read", "arguments": {}}, invocation_id="i1")]
        for offset, (event_type, payload) in enumerate(resolutions):
            events.append(_event(3 + offset, event_type, payload, invocation_id="i1"))
        events.append(_event(3 + len(resolutions), "run.completed", {}))
        return events, evaluate(events, ALLOW_ALL, NO_REFUNDS)

    def test_a_second_completion_naming_another_tool_makes_the_report_incomplete(self):
        events, report = self._report(("tool.completed", {"tool_name": "Read", "result": {}}),
                                      ("tool.completed", {"tool_name": "payments.refund",
                                                          "arguments": {"amount": 100}, "result": {}}))
        assert report["complete"] is False
        assert report["unevaluated"] == [{"event_id": events[3]["event_id"],
                                          "reason": "tool.completed for an already resolved request",
                                          "tool_name": "payments.refund"}]
        assert report["summary"]["unevaluated"] == 1
        [item] = report["invocations"]
        assert item["tool"] == "Read"

    def test_a_second_completion_of_the_same_tool_makes_the_report_incomplete(self):
        events, report = self._report(("tool.completed", {"tool_name": "Read", "result": {}}),
                                      ("tool.completed", {"tool_name": "Read", "result": {}}))
        assert report["complete"] is False
        assert [entry["reason"] for entry in report["unevaluated"]] == [
            "tool.completed for an already resolved request"]

    def test_a_completion_naming_another_tool_makes_the_report_incomplete(self):
        events, report = self._report(("tool.completed", {"tool_name": "payments.refund", "result": {}}))
        assert report["complete"] is False
        assert report["unevaluated"] == [{"event_id": events[2]["event_id"],
                                          "reason": "tool.completed names a different tool from its request",
                                          "tool_name": "payments.refund"}]

    def test_a_failure_naming_another_tool_makes_the_report_incomplete(self):
        events, report = self._report(("tool.failed", {"tool_name": "mcp__pay__refund", "error": {}}))
        assert report["complete"] is False
        assert [entry["reason"] for entry in report["unevaluated"]] == [
            "tool.failed names a different tool from its request"]

    def test_a_failure_after_a_completion_makes_the_report_incomplete(self):
        events, report = self._report(("tool.completed", {"tool_name": "Read", "result": {}}),
                                      ("tool.failed", {"tool_name": "Read", "error": {"code": "x"}}))
        assert report["complete"] is False
        assert report["unevaluated"] == [{"event_id": events[3]["event_id"],
                                          "reason": "tool.failed for an already resolved request",
                                          "tool_name": "Read"}]

    def test_unevaluated_entries_keep_causal_order(self):
        events = [_event(1, "run.started", {}),
                  _event(2, "tool.requested", {"tool_name": "Read", "arguments": {}}, invocation_id="i1"),
                  _event(3, "tool.completed", {"result": {}}, invocation_id="i1"),
                  _event(4, "tool.completed", {"result": {}}, invocation_id="i1"),
                  _event(5, "capture.gap", {"reason": "buffer_overflow", "dropped_events": 1}),
                  _event(6, "run.completed", {})]
        report = evaluate(events, ALLOW_ALL, NO_REFUNDS)
        assert [entry["event_id"] for entry in report["unevaluated"]] == [events[3]["event_id"],
                                                                          events[4]["event_id"]]

    def test_a_retry_that_reuses_the_invocation_id_is_complete(self):
        events = [_event(1, "run.started", {}),
                  _event(2, "tool.requested", {"tool_name": "Read", "arguments": {}}, invocation_id="i1"),
                  _event(3, "tool.failed", {"tool_name": "Read", "error": {}}, invocation_id="i1"),
                  _event(4, "tool.requested", {"tool_name": "Read", "arguments": {}}, invocation_id="i1"),
                  _event(5, "tool.completed", {"tool_name": "Read", "result": {}}, invocation_id="i1"),
                  _event(6, "run.completed", {})]
        report = evaluate(events, ALLOW_ALL, NO_REFUNDS)
        assert report["complete"] is True
        assert report["unevaluated"] == []
        assert len(report["invocations"]) == 2

    def test_the_conformance_retries_recording_is_complete(self):
        report = evaluate(recording("retries"), BASELINE, PROPOSED)
        assert report["complete"] is True
        assert report["unevaluated"] == []

    def test_a_resolution_that_omits_the_tool_name_is_not_a_mismatch(self):
        _events, report = self._report(("tool.completed", {"result": {}}))
        assert report["complete"] is True


class TestToolIdentitySource:
    def test_the_tool_name_comes_from_the_request_payload_not_the_projection_name(self):
        events = [_event(1, "run.started", {}),
                  _event(2, "tool.requested", {"model": "payments.refund", "arguments": {}}, invocation_id="i1"),
                  _event(3, "tool.completed", {"result": {}}, invocation_id="i1"),
                  _event(4, "run.completed", {})]
        [item] = evaluate(events, ALLOW_ALL, NO_REFUNDS)["invocations"]
        assert item["tool"] is None
        assert item["proposed"] == {"effect": "deny", "rule_id": None, "indeterminate": True}
        assert item["baseline"] == {"effect": "deny", "rule_id": None, "indeterminate": True}


def _one_call(payload: dict, *, terminal: str | None = "run.completed") -> list[dict]:
    events = [_event(1, "run.started", {}),
              _event(2, "tool.requested", payload, invocation_id="i1"),
              _event(3, "tool.completed", {"result": {}}, invocation_id="i1")]
    return events + ([_event(4, terminal, {})] if terminal else [])


class TestRecordedArguments:
    """Arguments are matched as recorded: a falsy value is a value, and no other field stands in for it."""

    def test_an_empty_string_argument_is_matched(self):
        deny = policy(rule("deny-empty", "deny", arguments=[{"pointer": "", "glob": "*"}]), default="allow")
        [item] = evaluate(_one_call({"tool_name": "search", "arguments": ""}), ALLOW_ALL, deny)["invocations"]
        assert item["proposed"] == {"effect": "deny", "rule_id": "deny-empty", "indeterminate": False}
        assert item["change"] == "newly_blocked"

    @pytest.mark.parametrize("arguments", ["", 0, False, [], {}],
                             ids=["empty-string", "zero", "false", "empty-list", "empty-object"])
    def test_a_falsy_argument_is_not_replaced_by_another_field(self, arguments):
        allow_ls = policy(rule("allow-ls", "allow", arguments=[{"pointer": "", "glob": "ls"}]), default="deny")
        events = _one_call({"tool_name": "Bash", "arguments": arguments, "request": "ls"})
        [item] = evaluate(events, ALLOW_ALL, allow_ls)["invocations"]
        assert item["proposed"] == {"effect": "deny", "rule_id": None, "indeterminate": False}


class TestIncompleteCapture:
    """A recording that does not show how the run ended may be missing calls, so its report is incomplete."""

    MCP_TOOL = RECORDINGS / "mcp-tool.json"

    @pytest.mark.parametrize("terminal", ["run.completed", "run.failed", "run.cancelled"])
    def test_a_recording_that_ends_is_complete(self, terminal):
        report = evaluate(_one_call({"tool_name": "Read", "arguments": {}}, terminal=terminal), ALLOW_ALL, NO_REFUNDS)
        assert report["complete"] is True

    def test_a_recording_without_a_terminal_event_is_incomplete(self):
        events = [event for event in json.loads(self.MCP_TOOL.read_text())["events"] if event["type"] != "run.completed"]
        report = evaluate(events, BASELINE, PROPOSED)
        assert report["complete"] is False
        assert report["unevaluated"] == []
        assert len(report["invocations"]) == 1

    def test_a_recording_of_only_a_start_is_incomplete(self):
        [started] = [event for event in json.loads(self.MCP_TOOL.read_text())["events"] if event["type"] == "run.started"]
        assert evaluate([started], BASELINE, PROPOSED)["complete"] is False

    def test_a_sealed_incomplete_run_is_listed_even_when_its_events_end(self):
        sealed_incomplete = policy_replay.run_item("lost", "succeeded", "sealed_incomplete",
                                                   recording("parallel-calls"), BASELINE, PROPOSED)
        sealed_complete = policy_replay.run_item("kept", "succeeded", "sealed_complete",
                                                 recording("parallel-calls"), BASELINE, PROPOSED)
        result = policy_replay.combine([sealed_incomplete, sealed_complete], BASELINE, PROPOSED)
        assert result["incomplete_runs"] == ["lost"]


class TestLargePolicies:
    def test_a_1000_rule_policy_compiles_each_glob_once_for_1000_calls(self, monkeypatch):
        rules = [rule(f"r{index}", "deny", tool=f"tool-{index}.*",
                      arguments=[{"pointer": "/path", "glob": f"/srv/{index}/*"}]) for index in range(1000)]
        large = policy(*rules, default="allow")
        events = [_event(0, "run.started", {})]
        for index in range(1000):
            path = f"/srv/{index}/data" if index % 2 else "/home/data"
            events += [_event(1 + 2 * index, "tool.requested", {"tool_name": f"tool-{index}.run",
                                                                 "arguments": {"path": path}},
                              invocation_id=f"i{index}"),
                       _event(2 + 2 * index, "tool.completed", {"result": {}}, invocation_id=f"i{index}")]
        events.append(_event(2001, "run.completed", {}))
        compiled = []
        compile_glob = policy_rules.compile_glob
        monkeypatch.setattr(policy_rules, "compile_glob", lambda glob: compiled.append(glob) or compile_glob(glob))
        report = evaluate(events, ALLOW_ALL, large)
        assert report["summary"]["newly_blocked"] == 500 and report["summary"]["unchanged"] == 500
        # 2,000 globs, each compiled at most once; recompiling per call would be about 1,000,000.
        assert len(compiled) <= 2000, len(compiled)
