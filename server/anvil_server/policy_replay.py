"""Offline evaluation of tool policies over recorded runs (docs/policy-rules.md).

`evaluate` decides every recorded tool invocation under a baseline and a proposed
policy and classifies each change. It is a pure function of the recording and the two
policies: it folds the events with the playback projection and reads nothing else. It
never schedules a job, calls the broker, or runs an agent, tool or model. The report
carries the evaluator version, so its canonical hash is repeatable for a pinned
recording, pair of policies and evaluator version.

Evaluation fails closed. A call with no tool name is denied. A condition on an
argument the capture policy redacted cannot be known, so when the decision would turn
on it, the call is denied and the decision is marked indeterminate.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .canonical import canonical_hash
from .playback import PlaybackError, project, projection_hash
from .policy_rules import ArgumentMatch, Match, Policy, compile_glob

EVALUATOR_VERSION = "1"
CHANGES = ("unchanged", "newly_blocked", "newly_allowed", "newly_needs_approval")
_CHANGE_TO = {"deny": "newly_blocked", "allow": "newly_allowed", "ask": "newly_needs_approval"}
_MISSING = object()
_INDEX = re.compile(r"0|[1-9][0-9]*")


@dataclass(frozen=True)
class Call:
    """A recorded tool call as policies see it."""

    tool: str | None
    mcp_server: str | None
    arguments: Any
    redactions: tuple[str, ...] = ()


@dataclass(frozen=True)
class Decision:
    effect: str
    rule_id: str | None
    indeterminate: bool = False

    def as_report(self) -> dict[str, Any]:
        return {"effect": self.effect, "rule_id": self.rule_id, "indeterminate": self.indeterminate}


def call_identity(name: object) -> tuple[str | None, str | None]:
    """Split a recorded tool name into ``(tool, mcp_server)``.

    Claude Code and the Agent SDK name MCP tools ``mcp__<server>__<tool>``. Any other
    name is a tool from no MCP server, and a missing or empty name identifies nothing.
    """
    if not isinstance(name, str) or not name:
        return None, None
    parts = name.split("__", 2)
    if len(parts) == 3 and parts[0] == "mcp" and parts[1] and parts[2]:
        return parts[2], parts[1]
    return name, None


def _tokens(pointer: str) -> list[str]:
    return [token.replace("~1", "/").replace("~0", "~") for token in pointer.split("/")[1:]]


def resolve(document: Any, pointer: str) -> Any:
    """The value at an RFC 6901 ``pointer``, or ``_MISSING``."""
    value = document
    for token in _tokens(pointer):
        if isinstance(value, dict):
            value = value.get(token, _MISSING)
        elif isinstance(value, list) and _INDEX.fullmatch(token):
            value = value[int(token)] if int(token) < len(value) else _MISSING
        else:
            return _MISSING
        if value is _MISSING:
            return _MISSING
    return value


def argument_redactions(redactions: object) -> tuple[str, ...]:
    """Pointers into the arguments, from a payload's ``redactions`` (payload pointers)."""
    found = []
    for item in redactions if isinstance(redactions, list) else ():
        path = item.get("path") if isinstance(item, dict) else item
        if isinstance(path, str) and (path == "/arguments" or path.startswith("/arguments/")):
            found.append(path.removeprefix("/arguments"))
    return tuple(found)


def _overlaps(pointer: str, redacted: str) -> bool:
    shorter, longer = sorted((_tokens(pointer), _tokens(redacted)), key=len)
    return longer[:len(shorter)] == shorter


def _condition(call: Call, condition: ArgumentMatch) -> bool | None:
    if any(_overlaps(condition.pointer, redacted) for redacted in call.redactions):
        return None
    value = resolve(call.arguments, condition.pointer)
    return isinstance(value, str) and compile_glob(condition.glob).fullmatch(value) is not None


def matches(call: Call, match: Match) -> bool | None:
    """Whether ``match`` holds for ``call``: True, False, or None when redaction hides it."""
    results: list[bool | None] = []
    if match.tool is not None:
        results.append(call.tool is not None and compile_glob(match.tool).fullmatch(call.tool) is not None)
    if match.mcp_server is not None:
        results.append(call.mcp_server is not None
                       and compile_glob(match.mcp_server).fullmatch(call.mcp_server) is not None)
    results.extend(_condition(call, condition) for condition in match.arguments or ())
    if False in results:
        return False
    if None in results:
        return None
    return True


def decide(policy: Policy, call: Call) -> Decision:
    """The first rule whose match holds decides; an unknowable match denies."""
    if call.tool is None:
        return Decision("deny", None, indeterminate=True)
    for rule in policy.rules:
        held = matches(call, rule.match)
        if held is None:
            return Decision("deny", rule.id, indeterminate=True)
        if held:
            return Decision(rule.effect, rule.id)
    return Decision(policy.default, None)


def change(baseline: Decision, proposed: Decision) -> str:
    if baseline.effect == proposed.effect:
        return "unchanged"
    return _CHANGE_TO[proposed.effect]


def policy_hash(policy: Policy) -> str:
    return canonical_hash(policy.model_dump(mode="json", exclude_none=True))


def evaluate(events: Iterable[Mapping[str, Any]], baseline: Policy, proposed: Policy) -> dict[str, Any]:
    """Decide every recorded tool invocation under both policies. Raises PlaybackError."""
    events = list(events)
    projection = project(events)
    requests = {str(event["event_id"]): event.get("payload") or {}
                for event in events if event.get("type") == "tool.requested"}
    invocations = []
    summary = dict.fromkeys(CHANGES, 0)
    for record in projection["invocations"]:
        if record["kind"] != "tool":
            continue
        tool, mcp_server = call_identity(record["name"])
        payload = requests[record["request_event_id"]]
        call = Call(tool, mcp_server, record["arguments"], argument_redactions(payload.get("redactions")))
        before, after = decide(baseline, call), decide(proposed, call)
        outcome = change(before, after)
        summary[outcome] += 1
        invocations.append({"invocation_id": record["invocation_id"],
                            "request_event_id": record["request_event_id"],
                            "tool": tool, "mcp_server": mcp_server,
                            "baseline": before.as_report(), "proposed": after.as_report(),
                            "change": outcome})
    return {"evaluator_version": EVALUATOR_VERSION,
            "projection_version": projection["projection_version"],
            "run_id": projection["run_id"],
            "projection_hash": projection_hash(projection),
            "baseline_policy_hash": policy_hash(baseline),
            "proposed_policy_hash": policy_hash(proposed),
            "summary": summary,
            "invocations": invocations}


def report_hash(report: Mapping[str, Any]) -> str:
    return canonical_hash(report)


def run_item(run_id: str, execution_state: str | None, capture_state: str | None,
             events: Iterable[Mapping[str, Any]], baseline: Policy, proposed: Policy) -> dict[str, Any]:
    """Evaluate one run. An unprojectable recording becomes an item with an error."""
    item: dict[str, Any] = {"run_id": run_id, "execution_state": execution_state,
                            "capture_state": capture_state, "blocks_successful_run": False,
                            "report": None, "report_hash": None, "error": None}
    try:
        report = evaluate(events, baseline, proposed)
    except PlaybackError as error:
        item["error"] = f"recording cannot be projected: {error}"
        return item
    item["report"] = report
    item["report_hash"] = report_hash(report)
    item["blocks_successful_run"] = execution_state == "succeeded" and report["summary"]["newly_blocked"] > 0
    return item


def combine(items: list[dict[str, Any]], baseline: Policy, proposed: Policy) -> dict[str, Any]:
    """One result over many runs, as the CLI prints it."""
    summary = dict.fromkeys(CHANGES, 0)
    for item in items:
        for change_kind, count in (item["report"] or {}).get("summary", {}).items():
            summary[change_kind] += count
    return {"evaluator_version": EVALUATOR_VERSION,
            "baseline_policy_hash": policy_hash(baseline), "proposed_policy_hash": policy_hash(proposed),
            "summary": summary,
            "blocked_successful_runs": [item["run_id"] for item in items if item["blocks_successful_run"]],
            "unprojectable_runs": [item["run_id"] for item in items if item["error"]],
            "runs": items}


def _cell(value: object) -> str:
    text = "—" if value is None else str(value)
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")


def render_markdown(result: Mapping[str, Any]) -> str:
    """A reviewer-facing summary of :func:`combine` output: totals, then every changed call."""
    lines = ["# Policy replay", "",
             f"Evaluator version {result['evaluator_version']}. "
             f"Baseline `{result['baseline_policy_hash'][:12]}`, proposed `{result['proposed_policy_hash'][:12]}`.",
             "", "| Change | Calls |", "|---|---|"]
    lines += [f"| {change_kind} | {count} |" for change_kind, count in result["summary"].items()]
    lines.append("")
    if result["blocked_successful_runs"]:
        lines.append("**Would block previously successful runs:** "
                     + ", ".join(f"`{run}`" for run in result["blocked_successful_runs"]))
        lines.append("")
    for item in result["runs"]:
        lines.append(f"## Run `{item['run_id']}` ({_cell(item['execution_state'])})")
        lines.append("")
        if item["error"]:
            lines += [f"Not evaluated: {_cell(item['error'])}", ""]
            continue
        changed = [call for call in item["report"]["invocations"] if call["change"] != "unchanged"]
        if not changed:
            lines += ["No decision changes.", ""]
            continue
        lines += ["| Tool | MCP server | Baseline | Proposed | Change |", "|---|---|---|---|---|"]
        for call in changed:
            before, after = call["baseline"], call["proposed"]
            lines.append(f"| {_cell(call['tool'])} | {_cell(call['mcp_server'])} "
                         f"| {before['effect']} ({_cell(before['rule_id'] or 'default')}) "
                         f"| {after['effect']} ({_cell(after['rule_id'] or 'default')})"
                         f"{' indeterminate' if after['indeterminate'] else ''} | {call['change']} |")
        lines.append("")
    return "\n".join(lines)
