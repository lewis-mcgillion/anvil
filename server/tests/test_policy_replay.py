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

    @pytest.mark.parametrize("entry", INDEX["cases"], ids=lambda entry: entry["case"])
    def test_the_fail_closed_cases_are_repeatable(self, entry: dict):
        events = json.loads((GOLDEN / entry["recording"]).read_text())["events"]
        report = evaluate(events, BASELINE, PROPOSED)
        assert report == json.loads((GOLDEN / entry["file"]).read_text())
        assert report_hash(report) == entry["sha256"]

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
        assert all(report["complete"] is not bool(report["unevaluated"]) for report in reports.values())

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
