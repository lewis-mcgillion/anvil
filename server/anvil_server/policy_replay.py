"""Offline evaluation of tool policies over recorded runs (docs/policy-rules.md).

`evaluate` decides every recorded tool invocation under a baseline and a proposed
policy and classifies each change. It is a pure function of the recording and the two
policies: it folds the events with the playback projection and reads nothing else. It
never schedules a job, calls the broker, or runs an agent, tool or model. The report
carries the evaluator version, so its canonical hash is repeatable for a pinned
recording, pair of policies and evaluator version.

Evaluation fails closed. A call whose tool name is missing or was redacted is denied
as indeterminate. A condition on an argument the capture policy redacted cannot be
known, so when the decision would turn on it, the call is denied and the decision is
marked indeterminate. Tool activity the projection could not tie to a request (a
resolution with no request, a capture gap, an unknown event type) cannot be decided at
all, so the report lists it under ``unevaluated`` and is marked incomplete. So is a
resolution the projection folds into a request it cannot be tied to unambiguously: a
second resolution of a request already resolved, or one naming a different tool. A
recording with no terminal run event is marked incomplete too: the run may have made
calls after its last recorded event.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from .canonical import NO_CANONICAL_FORM, CanonicalizationError, canonical_hash
from .playback import PlaybackError, order_events, project, projection_hash
from .policy_rules import ArgumentMatch, Match, Policy

EVALUATOR_VERSION = "2"
# Version 2 of the projection keeps a recorded falsy argument (``""``, ``0``, ``[]``)
# instead of replacing it with another field or ``None``.
_PROJECTION_VERSION = "2"
CHANGES = ("unchanged", "newly_blocked", "newly_allowed", "newly_needs_approval")
SUMMARY_KEYS = (*CHANGES, "indeterminate", "unevaluated")
REDACTION_MARKER = "[REDACTED]"
# Replay blockers that cannot hide a tool call: the call they concern was recorded and
# is decided, or they concern only a model. Every other blocker may hide one.
_HARMLESS_BLOCKERS = frozenset({
    "event marked replay unsafe", "tool invocation never resolved", "model invocation never resolved",
    "model.completed without a matching request", "model.failed without a matching request",
    "model.chunk without a matching request",
})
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
    identity_redacted: bool = False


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


def _payload_pointers(redactions: object) -> list[str]:
    found = []
    for item in redactions if isinstance(redactions, list) else ():
        path = item.get("path") if isinstance(item, dict) else item
        if isinstance(path, str):
            found.append(path)
    return found


def argument_redactions(redactions: object) -> tuple[str, ...]:
    """Pointers into the arguments, from a payload's ``redactions`` (payload pointers).

    A redaction of the whole payload (``""``) hides all of the arguments.
    """
    found = []
    for path in _payload_pointers(redactions):
        if path == "":
            found.append("")
        elif path == "/arguments" or path.startswith("/arguments/"):
            found.append(path.removeprefix("/arguments"))
    return tuple(found)


def identity_redacted(name: object, redactions: object) -> bool:
    """Whether the capture policy hid the recorded tool name, wholly or in part.

    A redaction pointer covering ``/tool_name`` says so, and so does the redaction
    marker inside the name: credential scrubbing replaces substrings of any payload
    string, the tool name included.
    """
    if isinstance(name, str) and REDACTION_MARKER in name:
        return True
    return any(_overlaps("/tool_name", path) for path in _payload_pointers(redactions))


def _overlaps(pointer: str, redacted: str) -> bool:
    shorter, longer = sorted((_tokens(pointer), _tokens(redacted)), key=len)
    return longer[:len(shorter)] == shorter


def _condition(call: Call, condition: ArgumentMatch) -> bool | None:
    if any(_overlaps(condition.pointer, redacted) for redacted in call.redactions):
        return None
    value = resolve(call.arguments, condition.pointer)
    return isinstance(value, str) and condition.pattern.fullmatch(value) is not None


def matches(call: Call, match: Match) -> bool | None:
    """Whether ``match`` holds for ``call``: True, False, or None when redaction hides it."""
    results: list[bool | None] = []
    if match.tool_pattern is not None:
        results.append(call.tool is not None and match.tool_pattern.fullmatch(call.tool) is not None)
    if match.mcp_server_pattern is not None:
        results.append(call.mcp_server is not None
                       and match.mcp_server_pattern.fullmatch(call.mcp_server) is not None)
    results.extend(_condition(call, condition) for condition in match.arguments or ())
    if False in results:
        return False
    if None in results:
        return None
    return True


def decide(policy: Policy, call: Call) -> Decision:
    """The first rule whose match holds decides; an unknowable match denies."""
    if call.tool is None or call.identity_redacted:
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


def unevaluated(projection: Mapping[str, Any]) -> list[dict[str, str]]:
    """Replay blockers that may hide a tool call, which no policy can then decide."""
    return [{"event_id": blocker["event_id"], "reason": blocker["reason"]}
            for blocker in projection["replay_blockers"] if blocker["reason"] not in _HARMLESS_BLOCKERS]


def ambiguous_resolutions(ordered: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Tool resolutions the projection matched by invocation id alone, but should not have.

    The projection ties ``tool.completed`` and ``tool.failed`` to the latest
    ``tool.requested`` with the same ``invocation_id``. A retry legitimately reuses the
    id: each attempt is a new request, resolved once. A second resolution of a request
    already resolved, or a resolution naming a tool other than its request's, could
    record a call no request describes, so it is listed with the tool name it records.
    ``ordered`` must be in causal order.
    """
    latest: dict[str, dict[str, Any]] = {}
    found = []
    for event in ordered:
        event_type = event.get("type")
        invocation_id = event.get("invocation_id")
        if invocation_id is None:
            continue
        payload = event.get("payload") or {}
        if event_type == "tool.requested":
            latest[str(invocation_id)] = {"tool_name": payload.get("tool_name"), "resolved": False}
            continue
        if event_type not in ("tool.completed", "tool.failed"):
            continue
        request = latest.get(str(invocation_id))
        if request is None:
            continue  # the projection reports it as a resolution without a matching request
        named = payload.get("tool_name")
        if request["resolved"]:
            reason = f"{event_type} for an already resolved request"
        elif "tool_name" in payload and named != request["tool_name"]:
            reason = f"{event_type} names a different tool from its request"
        else:
            reason = None
        request["resolved"] = True
        if reason is not None:
            found.append({"event_id": str(event["event_id"]), "reason": reason, "tool_name": named})
    return found


def evaluate(events: Iterable[Mapping[str, Any]], baseline: Policy, proposed: Policy) -> dict[str, Any]:
    """Decide every recorded tool invocation under both policies.

    Raises PlaybackError, or CanonicalizationError when the recording has no canonical hash.
    """
    events = list(events)
    projection = project(events, version=_PROJECTION_VERSION)
    requests = {str(event["event_id"]): event.get("payload") or {}
                for event in events if event.get("type") == "tool.requested"}
    invocations = []
    summary = dict.fromkeys(CHANGES, 0)
    indeterminate = 0
    for record in projection["invocations"]:
        if record["kind"] != "tool":
            continue
        payload = requests[record["request_event_id"]]
        name = payload.get("tool_name")
        tool, mcp_server = call_identity(name)
        call = Call(tool, mcp_server, record["arguments"], argument_redactions(payload.get("redactions")),
                    identity_redacted(name, payload.get("redactions")))
        before, after = decide(baseline, call), decide(proposed, call)
        outcome = change(before, after)
        summary[outcome] += 1
        indeterminate += before.indeterminate or after.indeterminate
        invocations.append({"invocation_id": record["invocation_id"],
                            "request_event_id": record["request_event_id"],
                            "tool": tool, "mcp_server": mcp_server,
                            "baseline": before.as_report(), "proposed": after.as_report(),
                            "change": outcome})
    ordered = order_events(events)
    position = {str(event["event_id"]): index for index, event in enumerate(ordered)}
    missed = sorted(unevaluated(projection) + ambiguous_resolutions(ordered),
                    key=lambda entry: position[entry["event_id"]])
    summary["indeterminate"] = indeterminate
    summary["unevaluated"] = len(missed)
    return {"evaluator_version": EVALUATOR_VERSION,
            "projection_version": projection["projection_version"],
            "run_id": projection["run_id"],
            "projection_hash": projection_hash(projection),
            "baseline_policy_hash": policy_hash(baseline),
            "proposed_policy_hash": policy_hash(proposed),
            "complete": not missed and projection["status"] != "running",
            "summary": summary,
            "invocations": invocations,
            "unevaluated": missed}


def report_hash(report: Mapping[str, Any]) -> str:
    return canonical_hash(report)


def run_item(run_id: str, execution_state: str | None, capture_state: str | None,
             events: Iterable[Mapping[str, Any]], baseline: Policy, proposed: Policy) -> dict[str, Any]:
    """Evaluate one run. An unprojectable recording becomes an item with an error.

    So does one that projects but has no canonical hash (an integer outside
    +/-(2^53 - 1), say): it ingests and seals, and must not fail the whole replay.
    The error names the generic reason, not the recorded value.
    """
    item: dict[str, Any] = {"run_id": run_id, "execution_state": execution_state,
                            "capture_state": capture_state, "blocks_successful_run": False,
                            "report": None, "report_hash": None, "error": None}
    try:
        report = evaluate(events, baseline, proposed)
        hashed = report_hash(report)
    except PlaybackError as error:
        item["error"] = f"recording cannot be projected: {error}"
        return item
    except CanonicalizationError:
        item["error"] = "recording cannot be projected: " + NO_CANONICAL_FORM
        return item
    item["report"] = report
    item["report_hash"] = hashed
    item["blocks_successful_run"] = execution_state == "succeeded" and report["summary"]["newly_blocked"] > 0
    return item


def combine(items: list[dict[str, Any]], baseline: Policy, proposed: Policy) -> dict[str, Any]:
    """One result over many runs, as the CLI prints it.

    A run sealed incomplete is listed as incomplete even when its report is complete:
    the seal knows of lost events (a gap, a stream with no terminal) that the recording
    itself may not show.
    """
    summary = dict.fromkeys(SUMMARY_KEYS, 0)
    for item in items:
        for key, count in (item["report"] or {}).get("summary", {}).items():
            summary[key] = summary.get(key, 0) + count
    return {"evaluator_version": EVALUATOR_VERSION,
            "baseline_policy_hash": policy_hash(baseline), "proposed_policy_hash": policy_hash(proposed),
            "summary": summary,
            "blocked_successful_runs": [item["run_id"] for item in items if item["blocks_successful_run"]],
            "unprojectable_runs": [item["run_id"] for item in items if item["error"]],
            "incomplete_runs": [item["run_id"] for item in items if item["report"] is not None
                                and (item["report"].get("complete") is not True
                                     or item.get("capture_state") == "sealed_incomplete")],
            "runs": items}


_LINE_BREAKS = re.compile("[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]")


def _code(value: object, *, table: bool = False) -> str:
    """Recorded text as an inert Markdown code span: "—" for None.

    The fence is longer than any backtick run inside, so the text cannot close it,
    and nothing inside a code span renders as Markdown. Line breaks become spaces, so
    the text cannot end its line or table row, and a lone surrogate is written as its
    escape, so the output encodes. In a table cell ``|`` is escaped, which GFM unescapes
    inside the span.
    """
    if value is None:
        return "—"
    text = _LINE_BREAKS.sub(" ", str(value).encode("utf-8", "backslashreplace").decode())
    if table:
        text = text.replace("|", "\\|")
    if not text:
        return "` `"
    fence = "`" * (max(map(len, re.findall("`+", text)), default=0) + 1)
    if text[0] == "`" or text[-1] == "`" or (text[0] == text[-1] == " " and text.strip(" ")):
        text = f" {text} "
    return f"{fence}{text}{fence}"


def _recorded_tool(entry: Mapping[str, Any]) -> str:
    """The tool an ambiguous resolution names, for the entries that record one."""
    return "" if entry.get("tool_name") is None else f" (recorded tool {_code(entry['tool_name'])})"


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
                     + ", ".join(map(_code, result["blocked_successful_runs"])))
        lines.append("")
    if result.get("incomplete_runs"):
        lines.append("**Incomplete recordings, decisions unknown:** "
                     + ", ".join(map(_code, result["incomplete_runs"])))
        lines.append("")
    for item in result["runs"]:
        lines.append(f"## Run {_code(item['run_id'])} ({_code(item['execution_state'])})")
        lines.append("")
        if item["error"]:
            lines += [f"Not evaluated: {_code(item['error'])}", ""]
            continue
        missed = item["report"].get("unevaluated") or []
        if missed:
            noun = "event" if len(missed) == 1 else "events"
            lines += [f"Incomplete: {len(missed)} tool {noun} could not be evaluated.", ""]
            lines += [f"- {_code(entry['event_id'])}: {_code(entry['reason'])}{_recorded_tool(entry)}"
                      for entry in missed]
            lines.append("")
        changed = [call for call in item["report"]["invocations"] if call["change"] != "unchanged"]
        if not changed and missed:
            continue
        if not changed:
            lines += ["No decision changes.", ""]
            continue
        lines += ["| Tool | MCP server | Baseline | Proposed | Change |", "|---|---|---|---|---|"]
        for call in changed:
            before, after = call["baseline"], call["proposed"]
            lines.append(f"| {_code(call['tool'], table=True)} | {_code(call['mcp_server'], table=True)} "
                         f"| {before['effect']} ({before['rule_id'] or 'default'}) "
                         f"| {after['effect']} ({after['rule_id'] or 'default'})"
                         f"{' indeterminate' if after['indeterminate'] else ''} | {call['change']} |")
        lines.append("")
    return "\n".join(lines)
