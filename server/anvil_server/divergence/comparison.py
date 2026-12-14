"""Offline deterministic comparison and independent fail-closed gate statuses."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from typing import Any, Iterable, Mapping

import json

import anvil_schema

from .. import playback
from .alignment import (
    Recording,
    Alignment,
    InvocationGraph,
    align,
    build_graph,
    digest,
)
from .normalization import NormalizationPolicy, escape


# ---------------------------------------------------------------------------
# Legacy Gate / aggregate shim retained for the existing gate truth-table tests
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Gate:
    status: str
    exit_code: int


def aggregate(deterministic: str, judge: str, infrastructure: str,
              alignment_confidence: str, *, judge_required: bool = False) -> "Gate":
    if deterministic not in {"pass", "fail", "inconclusive"}:
        raise ValueError("Unknown deterministic status")
    if judge not in {"pass", "fail", "inconclusive", "not_run"}:
        raise ValueError("Unknown judge status")
    if infrastructure not in {"ok", "error", "cancelled", "timed_out"}:
        raise ValueError("Unknown infrastructure status")
    if alignment_confidence not in {"exact", "partial", "ambiguous"}:
        raise ValueError("Unknown alignment confidence")
    if type(judge_required) is not bool:
        raise ValueError("Judge gate must be explicitly boolean")
    if infrastructure == "cancelled":
        return Gate("cancelled", 4)
    if infrastructure in {"error", "timed_out"}:
        return Gate("infrastructure_error", 3)
    if deterministic == "fail" or (judge_required and judge == "fail"):
        return Gate("fail", 1)
    if deterministic != "pass" or alignment_confidence != "exact":
        return Gate("inconclusive", 5)
    if judge_required and judge != "pass":
        return Gate("inconclusive", 5)
    return Gate("pass", 0)


def _category(kind: str, path: str) -> str:
    field = path.split("/")[1] if path.startswith("/") else ""
    if field == "error" or kind.endswith(".failed"):
        return "error"
    if field in {"usage", "budget", "budgets", "duration_ms"}:
        return "budget"
    if field == "input":
        return "input"
    if kind == "model.requested":
        return "model_request"
    if field in {"tool_name", "arguments_schema_digest"}:
        return "tool_identity"
    if field == "arguments":
        return "tool_arguments"
    if field == "result":
        return "tool_result"
    if field in {"output", "content", "response", "chunk"}:
        return "output"
    return "control_flow" if field == "outcome" else "payload"


def _differences(before: object, after: object, path: str = ""):
    if digest(before) == digest(after):
        return
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys(), key=lambda key: key.encode("utf-16be")):
            child_path = path + "/" + escape(key)
            if key not in before or key not in after:
                yield child_path, key in before, before.get(key), key in after, after.get(key)
            else:
                yield from _differences(before[key], after[key], child_path)
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for index, (left, right) in enumerate(zip(before, after)):
            yield from _differences(left, right, path + "/" + str(index))
    else:
        yield path, True, before, True, after


def _invocation_events(graph_events: Mapping[str, Mapping[str, Any]]) -> dict[str, list[str]]:
    """Map invocation_id → [request_event_id, resolution_event_id] for each invocation."""
    from .alignment import _REQUEST_TYPES, _RESOLUTION_TYPES
    by_inv: dict[str, list[str]] = defaultdict(list)
    for event_id, event in graph_events.items():
        inv_id = event.get("invocation_id")
        if inv_id is not None:
            by_inv[str(inv_id)].append(event_id)

    def _sort_key(event_id: str) -> int:
        t = str(graph_events[event_id]["type"])
        if t in _REQUEST_TYPES:
            return 0
        if t in _RESOLUTION_TYPES:
            return 1
        return 2

    return {inv: sorted(ids, key=_sort_key) for inv, ids in by_inv.items()}


def _validate_recording(recording: Recording) -> None:
    """Validate event schemas and run-id consistency."""
    run_ids: set[str] = set()
    for event in recording.events:
        anvil_schema.validate("event", json.dumps(event))
        run_id = str(event.get("run_id", ""))
        if run_id:
            run_ids.add(run_id)
    if len(run_ids) > 1:
        raise ValueError(f"Recording contains events from multiple runs: {run_ids}")


def _validate_branches(recording: Recording) -> None:
    """Validate logical_branches sidecar."""
    for invocation_id, path in recording.logical_branches.items():
        if not isinstance(path, tuple):
            raise ValueError(
                f"logical_branches[{invocation_id!r}] must be a tuple, got {type(path).__name__}"
            )
        if len(path) == 0:
            raise ValueError(f"logical_branches[{invocation_id!r}] path must not be empty")


def _run_events_by_type(
    graph_events: Mapping[str, Mapping[str, Any]],
) -> dict[str, str]:
    """Map event_type → event_id for run-level events (run.started, run.completed, run.failed)."""
    result: dict[str, str] = {}
    for event_id, event in graph_events.items():
        t = str(event["type"])
        if t in ("run.started", "run.completed", "run.failed", "run.cancelled"):
            result[t] = event_id
    return result


def _renames(alignment: Alignment) -> dict[tuple[str, ...], tuple[Any, Any]]:
    """Pair a missing invocation with a same-slot extra invocation (rename detection)."""
    groups: dict[tuple[Any, ...], dict[str, list[Any]]] = defaultdict(
        lambda: {"missing": [], "extra": []}
    )
    for pair in alignment.pairs:
        if pair.status == "missing":
            invocation = pair.baseline
        elif pair.status == "extra":
            invocation = pair.candidate
        else:
            continue
        key = (invocation.parent or (), invocation.kind, invocation.ordinal)
        groups[key][pair.status].append(invocation)

    renames: dict[tuple[str, ...], tuple[Any, Any]] = {}
    for group in groups.values():
        if len(group["missing"]) != 1 or len(group["extra"]) != 1:
            continue
        left, right = group["missing"][0], group["extra"][0]
        if left.name == right.name:
            continue
        renames[left.identity] = (left, right)
    return renames


def _rebase_descendants(
    renames: Mapping[tuple[str, ...], tuple[Any, Any]],
    baseline: InvocationGraph,
    candidate: InvocationGraph,
) -> tuple[dict[tuple[str, ...], tuple[Any, Any]], set[tuple[str, ...]]]:
    by_identity = candidate.by_identity
    paired: dict[tuple[str, ...], tuple[Any, Any]] = {}
    consumed: set[tuple[str, ...]] = set()
    for old_prefix, (_, new_invocation) in renames.items():
        new_prefix = new_invocation.identity
        for invocation in baseline.invocations:
            identity = invocation.identity
            if len(identity) <= len(old_prefix) or identity[: len(old_prefix)] != old_prefix:
                continue
            rebased_identity = new_prefix + identity[len(old_prefix):]
            counterpart = by_identity.get(rebased_identity)
            if counterpart is None:
                continue
            paired[identity] = (invocation, counterpart)
            consumed.add(identity)
            consumed.add(rebased_identity)
    return paired, consumed


def _compare_pair(
    left_inv: Any,
    right_inv: Any,
    left_by_inv: dict[str, list[str]],
    right_by_inv: dict[str, list[str]],
    left_events: Mapping[str, Mapping[str, Any]],
    right_events: Mapping[str, Mapping[str, Any]],
    left_normalized: dict[str, Any],
    right_normalized: dict[str, Any],
    finding: Any,
) -> None:
    b_inv = left_inv.invocation_id or left_inv.event_id
    c_inv = right_inv.invocation_id or right_inv.event_id
    b_ids = left_by_inv.get(b_inv, [left_inv.event_id])
    c_ids = right_by_inv.get(c_inv, [right_inv.event_id])
    for before_id, after_id in zip(b_ids, c_ids):
        before_event, after_event = left_events[before_id], right_events[after_id]
        if before_event["type"] != after_event["type"]:
            finding("error", "/type", before_id, after_id,
                    True, before_event["type"], True, after_event["type"])
        for path, bp, before, ap, after in _differences(
            left_normalized[before_id], right_normalized[after_id]
        ):
            finding(_category(after_event["type"], path), "/payload" + path,
                    before_id, after_id, bp, before, ap, after)
    for before_id in b_ids[len(c_ids):]:
        finding("missing_event", "", before_id, None, True, left_events[before_id], False, None)
    for after_id in c_ids[len(b_ids):]:
        finding("extra_event", "", None, after_id, False, None, True, right_events[after_id])


def _compare_run_event(
    event_type: str,
    left_events: Mapping[str, Mapping[str, Any]],
    right_events: Mapping[str, Mapping[str, Any]],
    left_normalized: dict[str, Any],
    right_normalized: dict[str, Any],
    left_by_type: dict[str, str],
    right_by_type: dict[str, str],
    finding: Any,
) -> None:
    before_id = left_by_type.get(event_type)
    after_id = right_by_type.get(event_type)
    if before_id is None and after_id is None:
        return
    if before_id is None:
        finding("extra_event", "", None, after_id, False, None, True, right_events[after_id])
        return
    if after_id is None:
        finding("missing_event", "", before_id, None, True, left_events[before_id], False, None)
        return
    for path, bp, before, ap, after in _differences(
        left_normalized[before_id], right_normalized[after_id]
    ):
        finding(_category(event_type, path), "/payload" + path,
                before_id, after_id, bp, before, ap, after)


def _has_redactions(graph_events: Mapping[str, Mapping[str, Any]]) -> bool:
    for event in graph_events.values():
        redactions = (event.get("payload") or {}).get("redactions")
        if redactions:
            return True
    return False


def _has_disconnected_events(graph_events: Mapping[str, Mapping[str, Any]]) -> bool:
    for event in graph_events.values():
        if str(event["type"]) == "run.started":
            continue
        if not event.get("parent_event_ids"):
            return True
    return False


def _has_terminal_event(graph_events: Mapping[str, Mapping[str, Any]]) -> bool:
    for event in graph_events.values():
        if str(event["type"]) in ("run.completed", "run.failed", "run.cancelled"):
            return True
    return False


_COMPLETE_COMPLETENESS = frozenset({"sealed_complete"})


def compare_recording(
    baseline: "Recording | Iterable[Mapping[str, Any]]",
    candidate: "Recording | Iterable[Mapping[str, Any]]",
    *,
    policy: NormalizationPolicy | None = None,
    judge: str = "not_run",
    infrastructure: str = "ok",
    judge_required: bool = False,
) -> dict:
    if not isinstance(baseline, Recording):
        baseline = Recording(tuple(baseline), "unknown")
    if not isinstance(candidate, Recording):
        candidate = Recording(tuple(candidate), "unknown")

    _validate_recording(baseline)
    _validate_recording(candidate)

    policy = policy if policy is not None else NormalizationPolicy()
    findings: list[dict] = []
    normalization_evidence: list[dict] = []
    issues: dict[str, list[str]] = {"baseline": [], "candidate": []}

    # Build graphs; treat ordering errors that indicate evidence gaps as issues,
    # but let structurally invalid recordings (cycles, duplicates) propagate.
    left: InvocationGraph | None = None
    right: InvocationGraph | None = None
    for attr, side, recording in (
        ("left", "baseline", baseline),
        ("right", "candidate", candidate),
    ):
        try:
            graph = build_graph(recording)
        except playback.MissingParentError as exc:
            issues[side].append(str(exc))
            graph = InvocationGraph((), (str(exc),), {})
        except playback.SequenceError as exc:
            msg = str(exc)
            if "gap" in msg:
                issues[side].append(msg)
                graph = InvocationGraph((), (msg,), {})
            else:
                raise
        if attr == "left":
            left = graph
        else:
            right = graph

    assert left is not None and right is not None

    # Capture completeness
    for side, recording in (("baseline", baseline), ("candidate", candidate)):
        if recording.capture_completeness not in _COMPLETE_COMPLETENESS:
            issues[side].append(
                f"capture completeness: {recording.capture_completeness}"
            )

    # Redactions are evidence gaps
    for side, graph in (("baseline", left), ("candidate", right)):
        if _has_redactions(graph.events):
            issues[side].append("recording contains redacted payloads")

    # Disconnected events (non-start events with no causal parents) are evidence gaps
    for side, graph in (("baseline", left), ("candidate", right)):
        if _has_disconnected_events(graph.events):
            issues[side].append("recording contains events with no causal parents")

    # Missing terminal event or empty recording is an evidence gap
    for side, graph in (("baseline", left), ("candidate", right)):
        if not _has_terminal_event(graph.events):
            issues[side].append("recording has no terminal event (run.completed/run.failed)")

    # Normalize all event payloads
    normalized: list[dict[str, Any]] = []
    for side, graph in (("baseline", left), ("candidate", right)):
        payloads: dict[str, Any] = {}
        for identifier, event in graph.events.items():
            payload, applied = policy.apply(event["payload"])
            payloads[identifier] = payload
            if applied:
                normalization_evidence.append({
                    "side": side, "event_id": identifier, "pointers": list(applied),
                    "original_sha256": digest(event["payload"]),
                    "normalized_sha256": digest(payload),
                })
        normalized.append(payloads)

    configured = set(policy.ignore_pointers + policy.text_pointers)
    matched_ptrs = {pointer for row in normalization_evidence for pointer in row["pointers"]}
    if configured - matched_ptrs:
        raise ValueError(
            "Normalization pointers matched no payload: "
            + ", ".join(sorted(configured - matched_ptrs))
        )

    def finding(
        category: str,
        path: str,
        before_id: str | None,
        after_id: str | None,
        before_present: bool,
        before: object,
        after_present: bool,
        after: object,
    ) -> None:
        findings.append({
            "category": category,
            "path": path,
            "baseline_event_id": before_id,
            "candidate_event_id": after_id,
            "baseline_present": before_present,
            "candidate_present": after_present,
            "baseline_sha256": digest(before) if before_present else None,
            "candidate_sha256": digest(after) if after_present else None,
        })

    # Build invocation → event-ids maps
    left_by_inv = _invocation_events(left.events)
    right_by_inv = _invocation_events(right.events)

    # Compare run-level events directly
    left_by_type = _run_events_by_type(left.events)
    right_by_type = _run_events_by_type(right.events)
    for event_type in ("run.started", "run.completed", "run.failed", "run.cancelled"):
        _compare_run_event(
            event_type, left.events, right.events,
            normalized[0], normalized[1],
            left_by_type, right_by_type, finding,
        )

    # Align invocations and compare
    alignment = align(left, right)

    renames = _renames(alignment)
    renamed_identities: set[tuple[str, ...]] = set(renames)
    for _, right_inv in renames.values():
        renamed_identities.add(right_inv.identity)

    rebased, rebased_identities = _rebase_descendants(renames, left, right)
    renamed_identities |= rebased_identities

    # Compare renamed invocations (they're different names but same slot → category finding)
    for old_identity, (left_inv, right_inv) in sorted(renames.items()):
        _compare_pair(
            left_inv, right_inv, left_by_inv, right_by_inv,
            left.events, right.events, normalized[0], normalized[1], finding,
        )

    # Compare rebased descendants of renamed invocations
    for identity, (left_inv, right_inv) in sorted(rebased.items()):
        _compare_pair(
            left_inv, right_inv, left_by_inv, right_by_inv,
            left.events, right.events, normalized[0], normalized[1], finding,
        )

    # Compare matched pairs
    for pair in alignment.matched:
        if pair.identity in renamed_identities:
            continue
        _compare_pair(
            pair.baseline, pair.candidate, left_by_inv, right_by_inv,
            left.events, right.events, normalized[0], normalized[1], finding,
        )

    # Unmatched missing / extra (excluding renamed)
    for pair in alignment.missing:
        if pair.baseline is None or pair.identity in renamed_identities:
            continue
        b_inv = pair.baseline.invocation_id or pair.baseline.event_id
        for eid in left_by_inv.get(b_inv, [pair.baseline.event_id]):
            finding("missing_event", "", eid, None, True, left.events[eid], False, None)

    for pair in alignment.extra:
        if pair.candidate is None or pair.identity in renamed_identities:
            continue
        c_inv = pair.candidate.invocation_id or pair.candidate.event_id
        for eid in right_by_inv.get(c_inv, [pair.candidate.event_id]):
            finding("extra_event", "", None, eid, False, None, True, right.events[eid])

    # Propagate alignment gaps into issues
    for gap in left.gaps:
        issues["baseline"].append(gap)
    for gap in right.gaps:
        issues["candidate"].append(gap)

    has_evidence_issues = bool(issues["baseline"] or issues["candidate"])
    has_findings = bool(findings)

    # Downgrade confidence when there are evidence issues or alignment gaps
    reported_confidence = alignment.confidence
    if has_evidence_issues and reported_confidence == "exact":
        reported_confidence = "partial"

    if reported_confidence in ("ambiguous", "partial") and not has_findings:
        deterministic = "inconclusive"
    elif has_findings:
        deterministic = "fail"
    else:
        deterministic = "pass" if not has_evidence_issues else "inconclusive"

    gate = aggregate(deterministic, judge, infrastructure, reported_confidence,
                     judge_required=judge_required)

    alignment_dict = alignment.describe()
    alignment_dict["ambiguous_baseline"] = [
        p.baseline.describe() for p in alignment.ambiguous if p.baseline is not None
    ]
    alignment_dict["ambiguous_candidate"] = [
        p.candidate.describe() for p in alignment.ambiguous if p.candidate is not None
    ]

    return {
        "report_version": "1",
        "normalization": policy.descriptor(),
        "projection_version": "causal-payload-v1",
        "recording_sha256": {
            "baseline": digest(sorted(left.events.values(), key=lambda e: e["event_id"])),
            "candidate": digest(sorted(right.events.values(), key=lambda e: e["event_id"])),
        },
        "deterministic": deterministic,
        "judge": judge,
        "infrastructure": infrastructure,
        "alignment_confidence": reported_confidence,
        "judge_required": judge_required,
        "gate": asdict(gate),
        "alignment": alignment_dict,
        "evidence_issues": {k: list(v) for k, v in issues.items()},
        "normalization_evidence": sorted(
            normalization_evidence, key=lambda row: (row["side"], row["event_id"])
        ),
        "findings": sorted(
            findings,
            key=lambda row: (
                row["category"],
                row["baseline_event_id"] or "",
                row["candidate_event_id"] or "",
                row["path"],
            ),
        ),
    }
