"""Pure, versioned playback projection over immutable captured events.

Playback is read-only by construction. Nothing in this module executes agent
code, invokes tools or contacts a model provider; it folds stored events into a
state document. The projection is a pure function of ``(events, version)``, so
the canonical projection hash is stable across processes, operating systems and
ingestion orders.

Ordering never uses ``occurred_at``. Captured wall-clock timestamps come from
unsynchronised machines and are presentation data only. Order is derived from
declared causal parents plus per-stream sequence, with a total, deterministic
tie-break on ``(stream_id, sequence, event_id)``.

Failures are explicit: missing causal parents, causal cycles, per-stream
sequence gaps or duplicates, and unknown projection versions all raise
:class:`PlaybackError` rather than producing a partial projection. The module
holds no resources, so there is nothing to release; callers own cancellation of
any surrounding operation.
"""

from __future__ import annotations

import heapq
from collections import defaultdict
from typing import Any, Iterable, Mapping, Sequence

from .canonical import canonical_hash

__all__ = [
    "PROJECTION_VERSION",
    "SUPPORTED_PROJECTION_VERSIONS",
    "PlaybackError",
    "CausalCycleError",
    "MissingParentError",
    "SequenceError",
    "order_events",
    "project",
    "projection_hash",
    "ProjectionIndex",
]

PROJECTION_VERSION = "1"
#: Version 2 reads the field names schemas/v1 and the SDK emit (message
#: ``content``, capture-gap ``expected_count``, fault ``fault_type``), and keeps
#: falsy arguments and results. Version 1 is frozen: its published hashes and
#: output never change, and it stays the default.
SUPPORTED_PROJECTION_VERSIONS = frozenset({"1", "2"})

_TERMINAL_STATUS = {
    "run.completed": "succeeded",
    "run.failed": "failed",
    "run.cancelled": "cancelled",
}

_REQUEST_TYPES = {"tool.requested": "tool", "model.requested": "model"}
_RESOLUTION_TYPES = {
    "tool.completed": ("tool", "completed"),
    "tool.failed": ("tool", "failed"),
    "model.completed": ("model", "completed"),
    "model.failed": ("model", "failed"),
}


class PlaybackError(ValueError):
    """Base class for projection failures. Playback fails closed."""


class MissingParentError(PlaybackError):
    """A declared causal parent is not present in the supplied events."""


class CausalCycleError(PlaybackError):
    """Causal parent references form a cycle, so no causal order exists."""


class SequenceError(PlaybackError):
    """A stream has duplicate or non-contiguous sequence numbers."""


def _event_key(event: Mapping[str, Any]) -> tuple[str, int, str]:
    return (str(event["stream_id"]), int(event["sequence"]), str(event["event_id"]))


def _parents(event: Mapping[str, Any]) -> list[str]:
    return [str(parent) for parent in event.get("parent_event_ids") or []]


def order_events(events: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Return events in deterministic causal order.

    The result depends only on event content, never on the iteration order of
    the input or on captured timestamps. Within the constraints imposed by
    causal parents and per-stream sequence, events are emitted in ascending
    ``(stream_id, sequence, event_id)`` order so concurrent branches interleave
    identically on every run.
    """
    materialized = list(events)
    ordered = _sequence_order(materialized)
    return ordered if ordered is not None else _causal_order(materialized)


def _sequence_order(events: list[Mapping[str, Any]]) -> list[Mapping[str, Any]] | None:
    """The causal order of a valid one-stream recording, or ``None``.

    Each event of a stream depends on the one before it, so one stream has
    exactly one causal order, its sequence order, as long as every parent comes
    earlier in it. That is checked here without building the dependency graph,
    which cost a cold seek into a 10k-event recording tens of milliseconds
    (#477). Anything else, including every invalid recording, returns ``None``
    so :func:`_causal_order` orders it or raises its error.
    """
    try:
        if not events:
            return None
        stream_id = str(events[0]["stream_id"])
        if any(str(event["stream_id"]) != stream_id for event in events):
            return None
        ordered = sorted(events, key=lambda item: int(item["sequence"]))
        first = int(ordered[0]["sequence"])
        seen: set[str] = set()
        for offset, event in enumerate(ordered):
            if int(event["sequence"]) != first + offset:
                return None
            for parent in event.get("parent_event_ids") or ():
                if str(parent) not in seen:
                    return None
            event_id = str(event["event_id"])
            if event_id in seen:
                return None
            seen.add(event_id)
    except (KeyError, OverflowError, TypeError, ValueError):
        return None  # malformed: the causal sort raises what it always raised
    return ordered


def _causal_order(materialized: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Order any recording by causal parents and per-stream sequence."""
    by_id: dict[str, Mapping[str, Any]] = {}
    for event in materialized:
        event_id = str(event["event_id"])
        if event_id in by_id:
            raise PlaybackError(f"Duplicate event identity {event_id}")
        by_id[event_id] = event

    per_stream: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for event in materialized:
        per_stream[str(event["stream_id"])].append(event)

    dependencies: dict[str, set[str]] = {event_id: set() for event_id in by_id}
    dependents: dict[str, set[str]] = defaultdict(set)

    for stream_id, stream_events in per_stream.items():
        stream_events.sort(key=lambda item: int(item["sequence"]))
        sequences = [int(item["sequence"]) for item in stream_events]
        if len(set(sequences)) != len(sequences):
            raise SequenceError(f"Stream {stream_id} has duplicate sequence numbers")
        if any(right != left + 1 for left, right in zip(sequences, sequences[1:])):
            raise SequenceError(f"Stream {stream_id} has a sequence gap")
        for previous, current in zip(stream_events, stream_events[1:]):
            earlier, later = str(previous["event_id"]), str(current["event_id"])
            dependencies[later].add(earlier)
            dependents[earlier].add(later)

    for event in materialized:
        event_id = str(event["event_id"])
        for parent in _parents(event):
            if parent not in by_id:
                raise MissingParentError(
                    f"Event {event_id} references absent causal parent {parent}"
                )
            if parent == event_id:
                raise CausalCycleError(f"Event {event_id} is its own causal parent")
            dependencies[event_id].add(parent)
            dependents[parent].add(event_id)

    ready: list[tuple[tuple[str, int, str], str]] = [
        (_event_key(by_id[event_id]), event_id)
        for event_id, parents in dependencies.items()
        if not parents
    ]
    heapq.heapify(ready)

    ordered: list[Mapping[str, Any]] = []
    remaining = dict(dependencies)
    while ready:
        _, event_id = heapq.heappop(ready)
        ordered.append(by_id[event_id])
        for dependent in sorted(dependents[event_id]):
            remaining[dependent].discard(event_id)
            if not remaining[dependent]:
                heapq.heappush(ready, (_event_key(by_id[dependent]), dependent))

    if len(ordered) != len(materialized):
        unresolved = sorted(set(by_id) - {str(item["event_id"]) for item in ordered})
        raise CausalCycleError(
            f"Causal cycle involving {len(unresolved)} events, first {unresolved[0]}"
        )
    return ordered


def _initial_state(run_id: str | None, version: str) -> dict[str, Any]:
    return {
        "projection_version": version,
        "run_id": run_id,
        "status": "running",
        "event_count": 0,
        "streams": {},
        "messages": [],
        "invocations": [],
        "checkpoints": [],
        "capture_gaps": [],
        "faults": [],
        "replay_blockers": [],
    }


def _apply(
    state: dict[str, Any],
    event: Mapping[str, Any],
    invocations: dict[tuple[str, str], dict[str, Any]],
) -> None:
    """Fold a single event into ``state`` in place.

    ``invocations`` maps ``(invocation_id, kind)`` to the latest invocation
    record of that identity in ``state``, so a resolution finds its request in
    constant time. Pure with respect to the outside world: it reads only
    ``event`` and mutates only ``state`` and ``invocations``.
    """
    event_type = str(event["type"])
    event_id = str(event["event_id"])
    stream_id = str(event["stream_id"])
    payload = event.get("payload") or {}
    invocation_id = event.get("invocation_id")
    invocation_id = str(invocation_id) if invocation_id is not None else None

    state["event_count"] += 1
    if state["run_id"] is None and event.get("run_id") is not None:
        state["run_id"] = str(event["run_id"])

    stream = state["streams"].setdefault(
        stream_id, {"event_count": 0, "first_sequence": int(event["sequence"]), "last_sequence": None}
    )
    stream["event_count"] += 1
    stream["last_sequence"] = int(event["sequence"])

    if payload.get("replay_safe") is False:
        state["replay_blockers"].append({"event_id": event_id, "reason": "event marked replay unsafe"})

    if event_type in _TERMINAL_STATUS:
        state["status"] = _TERMINAL_STATUS[event_type]
        return
    if event_type == "run.started":
        state["status"] = "running"
        return
    v2 = state["projection_version"] == "2"
    if event_type == "message.created":
        state["messages"].append(
            {
                "event_id": event_id,
                "role": payload.get("role"),
                ("content" if v2 else "text"): payload.get("content" if v2 else "text"),
                "invocation_id": invocation_id,
            }
        )
        return
    if event_type == "state.checkpoint":
        state["checkpoints"].append({"event_id": event_id, "state": payload.get("state")})
        return
    if event_type == "capture.gap":
        gap = {"event_id": event_id, "stream_id": stream_id, "reason": payload.get("reason")}
        if v2:
            gap.update(after_sequence=payload.get("after_sequence"),
                       expected_count=payload.get("expected_count"),
                       detail=payload.get("detail"))
        else:
            gap["dropped_events"] = payload.get("dropped_events")
        state["capture_gaps"].append(gap)
        state["replay_blockers"].append({"event_id": event_id, "reason": "capture gap"})
        return
    if event_type == "fault.applied":
        fault = {"event_id": event_id, "fault_id": payload.get("fault_id")}
        if v2:
            fault.update(fault_type=payload.get("fault_type"),
                         target_invocation_id=payload.get("target_invocation_id"))
        else:
            fault.update(kind=payload.get("kind"), target=payload.get("target"))
        state["faults"].append(fault)
        return
    if event_type in _REQUEST_TYPES:
        record = {
            "invocation_id": invocation_id,
            "kind": _REQUEST_TYPES[event_type],
            "name": payload.get("tool_name") or payload.get("model"),
            "status": "pending",
            "request_event_id": event_id,
            "arguments": _either(payload, "arguments", "request", present=v2),
            "result": None,
            "error": None,
            "chunks": [],
            }
        state["invocations"].append(record)
        if invocation_id is not None:
            invocations[(invocation_id, record["kind"])] = record
        return
    if event_type in _RESOLUTION_TYPES:
        kind, status = _RESOLUTION_TYPES[event_type]
        record = invocations.get((invocation_id, kind))
        if record is None:
            state["replay_blockers"].append(
                {"event_id": event_id, "reason": f"{event_type} without a matching request"}
            )
            return
        record["status"] = status
        record["result"] = _either(payload, "result", "response", present=v2)
        record["error"] = payload.get("error")
        return
    if event_type == "model.chunk":
        record = invocations.get((invocation_id, "model"))
        if record is None:
            state["replay_blockers"].append(
                {"event_id": event_id, "reason": "model.chunk without a matching request"}
            )
            return
        # ``chunk`` and ``chunk_index`` are the fields published in schemas/v1
        # and emitted by both the capture SDK and the ADK adapter. Reading any
        # other name silently drops streamed content from the projection.
        record["chunks"].append(
            {
                "event_id": event_id,
                "chunk_index": payload.get("chunk_index"),
                "chunk": payload.get("chunk"),
            }
        )
        return
    state["replay_blockers"].append({"event_id": event_id, "reason": f"unknown event type {event_type}"})


def _either(payload: Mapping[str, Any], first: str, second: str, *, present: bool) -> Any:
    """``first`` if the payload has it, else ``second``.

    Version 2 asks whether the field is *present*, so a recorded ``0``,
    ``False``, ``""`` or ``[]`` is kept. Version 1 asked whether it was truthy,
    which replaced those values with the other field or ``None``; it keeps that
    behaviour so its published hashes stay valid.
    """
    if present:
        return payload[first] if first in payload else payload.get(second)
    return payload.get(first) or payload.get(second)


def _finalize(state: dict[str, Any]) -> dict[str, Any]:
    pending = [record for record in state["invocations"] if record["status"] == "pending"]
    for record in pending:
        state["replay_blockers"].append(
            {
                "event_id": record["request_event_id"],
                "reason": f"{record['kind']} invocation never resolved",
            }
        )
    state["replay_eligible"] = not state["replay_blockers"]
    return state


def project(
    events: Iterable[Mapping[str, Any]],
    *,
    version: str = PROJECTION_VERSION,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Fold ``events`` into a read-only projection under a pinned ``version``.

    Raises :class:`PlaybackError` for unknown versions or any ordering problem.
    No job is scheduled and no external system is contacted.
    """
    if version not in SUPPORTED_PROJECTION_VERSIONS:
        raise PlaybackError(f"Unsupported projection version {version!r}")
    state = _initial_state(run_id, version)
    invocations: dict[tuple[str, str], dict[str, Any]] = {}
    for event in order_events(events):
        _apply(state, event, invocations)
    return _finalize(state)


def projection_hash(projection: Mapping[str, Any]) -> str:
    """Return the canonical SHA-256 of a projection document."""
    return canonical_hash(projection)


class ProjectionIndex:
    """Seekable projection over events ordered once.

    :meth:`at` folds the ordered prefix, so a seek returns exactly the
    projection that folding the same prefix from scratch would produce. The
    index holds no state snapshots: the projection at a position holds an entry
    for nearly every event before it, so copying a snapshot costs as much as
    folding the prefix again, and keeping one per checkpoint grows with the
    square of the recording length.
    """

    def __init__(
        self,
        events: Iterable[Mapping[str, Any]],
        *,
        version: str = PROJECTION_VERSION,
        run_id: str | None = None,
    ) -> None:
        if version not in SUPPORTED_PROJECTION_VERSIONS:
            raise PlaybackError(f"Unsupported projection version {version!r}")
        self.version = version
        self._run_id = run_id
        self.events: list[Mapping[str, Any]] = order_events(events)
        self._positions = {
            str(event["event_id"]): position for position, event in enumerate(self.events, start=1)
        }

    def __len__(self) -> int:
        return len(self.events)

    def cursor(self, position: int) -> str | None:
        """Return the opaque event cursor at ``position`` (1-based count)."""
        if position < 0 or position > len(self.events):
            raise IndexError(f"Position {position} is outside the recording")
        if position == 0:
            return None
        return str(self.events[position - 1]["event_id"])

    def position_of(self, cursor: str) -> int:
        """Return the prefix length that ends at ``cursor``."""
        try:
            return self._positions[cursor]
        except KeyError:
            raise PlaybackError(f"Cursor {cursor!r} is not part of this recording") from None

    def at(self, position: int) -> dict[str, Any]:
        """Return the projection of the first ``position`` ordered events."""
        if position < 0 or position > len(self.events):
            raise IndexError(f"Position {position} is outside the recording")
        state = _initial_state(self._run_id, self.version)
        invocations: dict[tuple[str, str], dict[str, Any]] = {}
        for event in self.events[:position]:
            _apply(state, event, invocations)
        return _finalize(state)

    def seek(self, cursor: str | None) -> dict[str, Any]:
        """Return the projection up to and including ``cursor``."""
        return self.at(0 if cursor is None else self.position_of(cursor))

    def full(self) -> dict[str, Any]:
        return self.at(len(self.events))
