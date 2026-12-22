"""Pure completeness and safe replay-eligibility checks.

The server seals runs with this module, through ``anvil_server.sealing``,
which re-exports it. It lives in ``anvil_schema`` so that a recorder sealing
a run without a server seals it with the same code.
"""

import hashlib
import json
from collections import Counter, defaultdict


class IncompleteCapture(ValueError):
    pass


_REQUESTS = {"tool.requested": "tool", "model.requested": "model"}
_RESOLUTIONS = {"tool.completed": "tool", "tool.failed": "tool",
                "model.completed": "model", "model.failed": "model"}


def _invocations_resolved(events: list[dict]) -> bool:
    """Whether every request is resolved by a later event of its own kind.

    Counting requests against resolutions of any kind let a tool call that
    only a model completion answered, or a completion stored before its
    request, seal as complete. Events are walked in stream order, so a
    resolution must follow the request it answers.
    """
    pending: Counter = Counter()
    for event in sorted(events, key=lambda item: (str(item["stream_id"]), item["sequence"])):
        kind = _REQUESTS.get(event["type"]) or _RESOLUTIONS.get(event["type"])
        if kind is None:
            continue
        key = (event.get("invocation_id"), kind)
        if key[0] is None:
            return False
        if event["type"] in _REQUESTS:
            pending[key] += 1
        elif pending[key] == 0:
            return False
        else:
            pending[key] -= 1
    return not +pending


_DONE = object()


def _has_causal_cycle(by_id: dict[str, dict]) -> bool:
    """Whether following parent links from any event returns to it.

    The walk keeps its own stack rather than recursing, so a chain of parent
    links longer than the interpreter's recursion limit is still checked.
    """
    visiting, visited = set(), set()
    for root in by_id:
        if root in visited:
            continue
        visiting.add(root)
        stack = [(root, iter(by_id[root].get("parent_event_ids", [])))]
        while stack:
            event_id, parents = stack[-1]
            parent = next(parents, _DONE)
            if parent is _DONE:
                stack.pop()
                visiting.remove(event_id)
                visited.add(event_id)
            elif parent in visiting:
                return True
            elif parent in by_id and parent not in visited:
                visiting.add(parent)
                stack.append((parent, iter(by_id[parent].get("parent_event_ids", []))))
    return False


def seal(run_id: str, project_id: str, events: list[dict], streams: list[dict],
         gaps: list[dict], acknowledge_incomplete: bool = False,
         schema_version: str = "1") -> dict:
    if schema_version not in {"1", "2"}:
        raise ValueError("Unsupported manifest schema version")
    if schema_version == "2" and any("content_hash" not in event for event in events):
        raise ValueError("Manifest schema version 2 requires every event content hash")
    issues = []
    terminals = {stream["stream_id"]: stream["terminal"] for stream in streams}
    if not terminals or not all(terminals.values()):
        issues.append("stream missing terminal")
    by_id = {event["event_id"]: event for event in events}
    if len(by_id) != len(events):
        issues.append("duplicate event identity")
    by_stream = defaultdict(list)
    for event in events:
        if not terminals.get(event["stream_id"]):
            issues.append("event belongs to unknown or incomplete stream")
        by_stream[event["stream_id"]].append(event["sequence"])
        if any(parent not in by_id for parent in event.get("parent_event_ids", [])):
            issues.append("missing causal parent")
    for sequences in by_stream.values():
        ordered = sorted(sequences)
        if (ordered[0] != 0 or len(set(ordered)) != len(ordered) or
                any(right != left + 1 for left, right in zip(ordered, ordered[1:]))):
            issues.append("sequence gap or duplicate")

    if _has_causal_cycle(by_id):
        issues.append("causal cycle")
    if not _invocations_resolved(events):
        issues.append("unmatched or ambiguous invocation")
    if gaps:
        issues.append("capture gap")
    if any(event["type"] == "capture.gap" for event in events):
        issues.append("capture gap")
    if issues and not acknowledge_incomplete:
        raise IncompleteCapture(issues[0])
    event_types = {event["type"] for event in events}
    outcome = "failed" if "run.failed" in event_types else "succeeded" if "run.completed" in event_types else "unknown"
    payload = json.dumps(events, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return {"schema_version": schema_version, "run_id": run_id, "project_id": project_id,
            "capture_completeness": "sealed_incomplete" if issues else "sealed_complete",
            "execution_outcome": outcome,
            "replay_eligibility": "eligible" if not issues and all(event.get("replay_safe") is True for event in events) else "ineligible",
            "event_count": len(events), "stream_count": len(streams), "capture_gaps": gaps,
            "payload_sha256": hashlib.sha256(payload).hexdigest()}
