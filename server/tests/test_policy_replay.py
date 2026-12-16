"""Offline policy evaluation over recordings (anvil_server.policy_replay)."""

from __future__ import annotations

import ast
import itertools
import json
import random
from pathlib import Path

import pytest

import anvil_server.policy_replay as policy_replay
from anvil_server.playback import PlaybackError
from anvil_server.policy_replay import (CHANGES, EVALUATOR_VERSION, Call, Decision, argument_redactions,
                                        call_identity, change, decide, evaluate, matches, report_hash,
                                        resolve)
from anvil_server.policy_rules import Match, parse_policy

ROOT = Path(__file__).resolve().parents[2]
CONFORMANCE = ROOT / "fixtures/conformance/v1"
GOLDEN = ROOT / "fixtures/policy-replay/v1"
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

    def test_combine_totals_and_lists(self):
        items = [policy_replay.run_item(name, "succeeded", None, recording(name), BASELINE, PROPOSED)
                 for name in ("errors", "parallel-calls", "missing-events", "retries")]
        result = policy_replay.combine(items, BASELINE, PROPOSED)
        assert result == {"evaluator_version": "1",
                          "baseline_policy_hash": policy_replay.policy_hash(BASELINE),
                          "proposed_policy_hash": policy_replay.policy_hash(PROPOSED),
                          "summary": {"unchanged": 1, "newly_blocked": 1, "newly_allowed": 2,
                                      "newly_needs_approval": 1},
                          "blocked_successful_runs": ["errors"], "unprojectable_runs": ["missing-events"],
                          "runs": items}

    def test_markdown(self):
        items = [policy_replay.run_item(name, state, None, recording(name), BASELINE, PROPOSED)
                 for name, state in (("errors", "succeeded"), ("missing-events", None), ("streaming", "succeeded"))]
        markdown = policy_replay.render_markdown(policy_replay.combine(items, BASELINE, PROPOSED))
        baseline, proposed = policy_replay.policy_hash(BASELINE), policy_replay.policy_hash(PROPOSED)
        assert markdown == "\n".join([
            "# Policy replay", "",
            f"Evaluator version 1. Baseline `{baseline[:12]}`, proposed `{proposed[:12]}`.", "",
            "| Change | Calls |", "|---|---|",
            "| unchanged | 0 |", "| newly_blocked | 1 |", "| newly_allowed | 0 |", "| newly_needs_approval | 0 |", "",
            "**Would block previously successful runs:** `errors`", "",
            "## Run `errors` (succeeded)", "",
            "| Tool | MCP server | Baseline | Proposed | Change |", "|---|---|---|---|---|",
            "| payments.charge | — | allow (default) | deny (no-payments) | newly_blocked |", "",
            "## Run `missing-events` (—)", "",
            "Not evaluated: recording cannot be projected: Stream 00000000-0000-7000-8000-000000000402 has a "
            "sequence gap", "",
            "## Run `streaming` (succeeded)", "", "No decision changes.", ""])

    def test_markdown_marks_indeterminate_decisions_and_escapes_cells(self):
        report = {"invocations": [{"tool": "a|b\\c\nd", "mcp_server": "srv", "change": "newly_blocked",
                                   "baseline": {"effect": "allow", "rule_id": None, "indeterminate": False},
                                   "proposed": {"effect": "deny", "rule_id": "r", "indeterminate": True}}]}
        result = {"evaluator_version": "1", "baseline_policy_hash": "a" * 64, "proposed_policy_hash": "b" * 64,
                  "summary": {}, "blocked_successful_runs": [], "runs": [
                      {"run_id": "x", "execution_state": "failed", "error": None, "report": report}]}
        lines = policy_replay.render_markdown(result).splitlines()
        assert "| a\\|b\\\\c d | srv | allow (default) | deny (r) indeterminate | newly_blocked |" in lines
        assert not any(line.startswith("**Would block") for line in lines)


class TestStrictBody:
    def test_duplicate_keys_and_non_finite_numbers_are_refused(self):
        from anvil_server.policy_replay_routes import _strict_json
        from anvil_server.policy_rules import PolicyError

        assert _strict_json(b'{"a": {"b": [1, {"c": 2}]}}') == {"a": {"b": [1, {"c": 2}]}}
        with pytest.raises(PolicyError, match="^duplicate key 'c' in a JSON object$"):
            _strict_json(b'{"a": {"c": 1, "b": 0, "c": 2}}')
        with pytest.raises(PolicyError, match="^NaN is not valid JSON$"):
            _strict_json(b'{"a": NaN}')

    def test_policy_problems_are_explained(self):
        from types import SimpleNamespace

        from anvil_server.policy_replay_routes import _explained

        request = SimpleNamespace(state=SimpleNamespace(request_id="req"))
        response = _explained(request, ValueError("x" * 2000))
        body = json.loads(response.body)
        assert response.status_code == 400
        assert body["code"] == "invalid_request" and body["detail"] == "x" * 1000
        assert body["request_id"] == "req"
