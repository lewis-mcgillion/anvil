"""Causal invocation alignment for run comparison (ANVIL-044).

Comparing two runs starts by deciding which invocation in the candidate
corresponds to which invocation in the baseline. Doing that by position fails
the moment anything interesting happens: a parallel branch finishes in a
different order, a retry adds a duplicate call, or a changed prompt moves a
whole subtree.

Alignment here is by *logical identity* rather than position. An invocation's
identity is the chain of invocation identities that caused it, plus its kind,
its name, and its ordinal among the siblings that share that parent, kind and
name. That choice has three consequences the acceptance criteria care about:

* **Parallel reordering is not a difference.** Sibling branches with different
  names are identified by name, not order, so swapping the completion order of
  two independent branches changes nothing.
* **Duplicates align one-to-one.** Repeated identical calls under the same
  parent are distinguished by ordinal, so two retries align with two retries
  and a third retry shows up as extra rather than corrupting the others.
* **A changed branch is localized.** Renaming a call makes that call missing and
  the new one extra, and its descendants are reported as missing or extra with
  it instead of being silently paired with unrelated nodes.

Alignment never decides whether two aligned invocations *differ*; that is
divergence detection's job. It reports structure only, and it fails closed:
where identity cannot be established the pair is ``ambiguous``, and where
evidence is incomplete the result is ``partial``. Neither may be read as a
match.

The module performs no I/O, schedules no jobs and contacts no external system,
so there is nothing to clean up and no cancellation semantics.
"""

from __future__ import annotations

import threading
import weakref
from collections import defaultdict
from dataclasses import dataclass, field, replace
from typing import Any, Iterable, Mapping, Reversible

from .. import playback
from ..canonical import canonical_hash

__all__ = [
    "ALIGNMENT_VERSION",
    "AlignmentError",
    "CausalPath",
    "Recording",
    "Invocation",
    "InvocationGraph",
    "AlignedPair",
    "Alignment",
    "build_graph",
    "align",
    "by_path",
    "digest",
    "path_order",
    "rebase_descendants",
]

ALIGNMENT_VERSION = "1"


@dataclass(frozen=True)
class Recording:
    events: tuple[Mapping[str, Any], ...]
    capture_completeness: str
    logical_branches: dict[str, tuple[str, ...]] = field(default_factory=dict)


def digest(value: Any) -> str:
    return canonical_hash(value)

# Alignment reuses playback's event vocabulary rather than restating it, so a
# new event type cannot be understood by one and ignored by the other.
_REQUEST_TYPES = playback._REQUEST_TYPES
_RESOLUTION_TYPES = playback._RESOLUTION_TYPES

#: Payload fields that name an invocation, in the published schema.
_NAME_FIELDS = ("tool_name", "model")


class AlignmentError(ValueError):
    """Raised when two graphs cannot be aligned at all."""


# CPython's tuple hash (xxHash-based, Objects/tupleobject.c) folds in one item
# at a time, so a path can extend its parent's state instead of rehashing.
_MASK = (1 << 64) - 1
_PRIME_1 = 11400714785074694791
_PRIME_2 = 14029467366897019727
_PRIME_5 = 2870177450012600261


def _fold(state: int, label: str) -> int:
    state = (state + (hash(label) & _MASK) * _PRIME_2) & _MASK
    state = ((state << 31) | (state >> 33)) & _MASK
    return (state * _PRIME_1) & _MASK


def _finish(state: int, length: int) -> int:
    state = (state + (length ^ (_PRIME_5 ^ 3527539))) & _MASK
    if state == _MASK:
        return 1546275796
    return state - (1 << 64) if state >= 1 << 63 else state


class CausalPath:
    """An invocation identity: the labels on its causal path, root first.

    It reads, compares, orders and hashes exactly like the tuple of its labels,
    so every report and hash built from it is unchanged. It is stored as a
    parent pointer plus one label, and each path is interned, so extending a
    path, hashing it and testing two paths for equality cost O(1) however deep
    the chain is. A tuple would copy and rehash the whole path at every level.
    The tuple of labels is built only when something reads it, such as a
    report listing the path, and is then kept.
    """

    __slots__ = ("parent", "label", "_length", "_state", "_hash", "_labels", "__weakref__")

    parent: CausalPath | None
    label: str | None
    _length: int
    _state: int
    _hash: int
    _labels: tuple[str, ...] | None

    def __len__(self) -> int:
        return self._length

    def __iter__(self) -> Any:
        return iter(self._tuple())

    def __getitem__(self, index: Any) -> Any:
        return self._tuple()[index]

    def __add__(self, labels: Any) -> CausalPath:
        if not isinstance(labels, (tuple, CausalPath)):
            return NotImplemented
        path = self
        for label in labels:
            path = path._child(label)
        return path

    def __hash__(self) -> int:
        return self._hash

    def __eq__(self, other: object) -> bool:
        if isinstance(other, CausalPath):
            return self is other
        if isinstance(other, tuple):
            return len(other) == self._length and self._tuple() == other
        return NotImplemented

    def __lt__(self, other: object) -> bool:
        return self._order(other) < 0

    def __le__(self, other: object) -> bool:
        return self._order(other) <= 0

    def __gt__(self, other: object) -> bool:
        return self._order(other) > 0

    def __ge__(self, other: object) -> bool:
        return self._order(other) >= 0

    def __repr__(self) -> str:
        return repr(self._tuple())

    def __reduce__(self) -> tuple[Any, ...]:
        return (_path_of, (self._tuple(),))

    def _order(self, other: object) -> int:
        """Compare as tuples do, walking up only to the common ancestor."""
        if not isinstance(other, CausalPath):
            if not isinstance(other, tuple):
                raise TypeError(f"cannot order CausalPath and {type(other).__name__}")
            mine = self._tuple()
            return (mine > other) - (mine < other)
        if self is other:
            return 0
        left, right = self, other
        while left._length > right._length:
            left = left.parent
        while right._length > left._length:
            right = right.parent
        if left is right:
            return -1 if self._length < other._length else 1
        while left.parent is not right.parent:
            left, right = left.parent, right.parent
        return -1 if left.label < right.label else 1

    def _tuple(self) -> tuple[str, ...]:
        """The labels as a tuple, kept once read.

        Reports list a path's labels, often for a path whose parent they have
        just listed, so it extends the nearest ancestor already read.
        """
        labels = self._labels
        if labels is None:
            suffix: list[str] = []
            node: CausalPath = self
            while node._labels is None:
                suffix.append(node.label)
                node = node.parent
            suffix.reverse()
            labels = self._labels = node._labels + tuple(suffix)
        return labels

    def _child(self, label: str) -> CausalPath:
        key = (self, label)
        with _INTERN_LOCK:
            child = _INTERNED.get(key)
            if child is None:
                child = _new_path(self, label)
                _INTERNED[key] = child
        return child


def _new_path(parent: CausalPath | None, label: str | None) -> CausalPath:
    path = object.__new__(CausalPath)
    path.parent = parent
    path.label = label
    path._labels = () if parent is None else None
    if parent is None:
        path._length, path._state = 0, _PRIME_5
    else:
        path._length, path._state = parent._length + 1, _fold(parent._state, label)
    path._hash = _finish(path._state, path._length) if _FOLDS_TUPLE_HASH else hash(tuple(path))
    return path


def _path_of(labels: tuple[str, ...]) -> CausalPath:
    return _ROOT + labels


# Another interpreter may hash tuples differently. A path must hash like its
# tuple, so there it hashes the tuple instead, which is correct but O(depth).
_FOLDS_TUPLE_HASH = _finish(_fold(_fold(_PRIME_5, "a"), "b"), 2) == hash(("a", "b"))


# Interning makes equal paths the same object, so equality is identity. The
# table holds paths weakly, so it never outlives the graphs that use them.
_INTERN_LOCK = threading.Lock()
_INTERNED: weakref.WeakValueDictionary[tuple[CausalPath, str], CausalPath] = (
    weakref.WeakValueDictionary()
)
_ROOT = _new_path(None, None)


def _as_path(identity: CausalPath | tuple[str, ...]) -> CausalPath:
    return identity if isinstance(identity, CausalPath) else _path_of(tuple(identity))


def path_order(identities: Iterable[CausalPath | tuple[str, ...]]) -> dict[CausalPath, int]:
    """Rank paths in the order their tuples sort in.

    Ordering two paths that split near the root would walk both up from their
    leaves, so sorting deep parallel branches by path is quadratic. This ranks
    every path in one preorder walk of the paths and their ancestors instead,
    with siblings in label order, which is tuple order: a prefix comes before
    its extensions, and paths that split compare by the labels where they do.
    """
    children: defaultdict[CausalPath, list[CausalPath]] = defaultdict(list)
    seen = {_ROOT}
    for identity in identities:
        node = _as_path(identity)
        while node not in seen:
            seen.add(node)
            children[node.parent].append(node)
            node = node.parent
    rank: dict[CausalPath, int] = {}
    stack = [_ROOT]
    while stack:
        node = stack.pop()
        rank[node] = len(rank)
        stack.extend(sorted(children.get(node, ()), key=lambda child: child.label, reverse=True))
    return rank


def by_path(pairs: Mapping[Any, Any]) -> list[tuple[Any, Any]]:
    """The items of a map keyed by identity, in identity order."""
    rank = path_order(pairs)
    return sorted(pairs.items(), key=lambda item: rank[item[0]])


def rebase_descendants(
    renames: Mapping[Any, tuple[Any, Any]],
    baseline: InvocationGraph,
    candidate: InvocationGraph,
) -> tuple[dict[Any, tuple[Any, Any]], set[Any]]:
    """Pair the descendants of a renamed invocation with their counterparts.

    Only exact matches are paired: the candidate must have an invocation whose
    identity is the baseline identity with the old prefix replaced by the new
    one. A descendant that also changed stays missing or extra, so a rename
    cannot hide a second change underneath it.

    A descendant's rebased path is its parent's rebased path plus its own
    label, so each baseline path is rebased once, from its parent's result.
    """
    by_identity = candidate.by_identity
    # Each path's rebased path, or None where no renamed call is above it.
    rebased: dict[CausalPath, CausalPath | None] = {_ROOT: None}
    for old, (_, new_invocation) in renames.items():
        rebased[_as_path(old)] = _as_path(new_invocation.identity)
    paired: dict[Any, tuple[Any, Any]] = {}
    consumed: set[Any] = set()

    for invocation in baseline.invocations:
        identity = invocation.identity
        if identity in renames:
            continue
        unresolved: list[CausalPath] = []
        node = _as_path(identity)
        while node not in rebased:
            unresolved.append(node)
            node = node.parent
        target = rebased[node]
        for node in reversed(unresolved):
            target = None if target is None else target._child(node.label)
            rebased[node] = target
        if target is None:
            continue
        counterpart = by_identity.get(target)
        if counterpart is None:
            continue
        paired[identity] = (invocation, counterpart)
        consumed.add(identity)
        consumed.add(target)
    return paired, consumed


@dataclass(frozen=True)
class Invocation:
    """One invocation and the causal path that identifies it."""

    identity: CausalPath | tuple[str, ...]
    kind: str
    name: str | None
    ordinal: int
    status: str
    event_id: str
    invocation_id: str | None
    arguments: Any = None
    result: Any = None
    error: Any = None
    parent: CausalPath | tuple[str, ...] | None = None
    concurrent: bool = False
    """Whether this invocation's ordinal was assigned among concurrent siblings.

    Sibling calls with the same parent, kind and name that run on different
    streams have no causal order between them, so their ordinals come from the
    deterministic tie-break on stream identity. That tie-break is stable within
    a run but meaningless across runs, because the two runs have different
    stream ids. Such an ordinal therefore cannot be used to pair one run's call
    with another's, and alignment reports it as ambiguous rather than guessing.
    """

    @property
    def is_identifiable(self) -> bool:
        """Whether this invocation has a name to be matched on.

        An unnamed invocation is a capture gap, not an anonymous match: two of
        them under the same parent cannot be told apart, so they are never
        paired silently.
        """
        return bool(self.name)

    def describe(self) -> dict[str, Any]:
        """Return the serializable identity recorded in reports."""
        return {
            "identity": list(self.identity),
            "kind": self.kind,
            "name": self.name,
            "ordinal": self.ordinal,
            "status": self.status,
            "event_id": self.event_id,
            "concurrent": self.concurrent,
        }


@dataclass(frozen=True)
class InvocationGraph:
    """The invocations of one run, keyed by logical identity."""

    invocations: tuple[Invocation, ...]
    gaps: tuple[str, ...] = ()
    events: dict[str, Mapping[str, Any]] = field(default_factory=dict)
    logical_branches: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def by_identity(self) -> dict[CausalPath | tuple[str, ...], Invocation]:
        return {invocation.identity: invocation for invocation in self.invocations}

    def __len__(self) -> int:
        return len(self.invocations)


@dataclass(frozen=True)
class AlignedPair:
    """One alignment decision.

    ``status`` is one of ``matched``, ``missing``, ``extra`` or ``ambiguous``.
    ``matched`` means the two invocations are the same logical step; it does
    *not* mean their contents are equal.
    """

    status: str
    identity: CausalPath | tuple[str, ...]
    baseline: Invocation | None = None
    candidate: Invocation | None = None
    reason: str | None = None

    def describe(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "identity": list(self.identity),
            "baseline": self.baseline.describe() if self.baseline else None,
            "candidate": self.candidate.describe() if self.candidate else None,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class Alignment:
    """The full alignment of two runs."""

    pairs: tuple[AlignedPair, ...]
    partial: bool
    reasons: tuple[str, ...] = field(default=())

    @property
    def matched(self) -> tuple[AlignedPair, ...]:
        return tuple(pair for pair in self.pairs if pair.status == "matched")

    @property
    def missing(self) -> tuple[AlignedPair, ...]:
        return tuple(pair for pair in self.pairs if pair.status == "missing")

    @property
    def extra(self) -> tuple[AlignedPair, ...]:
        return tuple(pair for pair in self.pairs if pair.status == "extra")

    @property
    def ambiguous(self) -> tuple[AlignedPair, ...]:
        return tuple(pair for pair in self.pairs if pair.status == "ambiguous")

    @property
    def is_complete(self) -> bool:
        """Whether every invocation aligned one-to-one with full evidence.

        Ambiguity and partial evidence both make this false. A comparison must
        not report equality on an alignment that is not complete.
        """
        return not self.partial and not self.ambiguous and not self.missing and not self.extra

    @property
    def confidence(self) -> str:
        """The published ``alignment_confidence`` value for this alignment.

        One of ``exact``, ``partial`` or ``ambiguous``, as defined in
        `docs/architecture.md`. Ambiguity outranks incompleteness: if any pair
        could not be identified, the whole alignment is ambiguous regardless of
        how complete the evidence is elsewhere.
        """
        if self.ambiguous:
            return "ambiguous"
        if self.partial:
            return "partial"
        return "exact"

    def describe(self) -> dict[str, Any]:
        return {
            "alignment_version": ALIGNMENT_VERSION,
            "alignment_confidence": self.confidence,
            "partial": self.partial,
            "reasons": list(self.reasons),
            "pairs": [pair.describe() for pair in self.pairs],
        }

    def alignment_hash(self) -> str:
        """Canonical hash of the full report, including per-run evidence.

        Two runs that align identically still produce different values here,
        because the report cites the event ids that justify each decision and
        those are genuinely different events. Use this to pin a stored report;
        use :meth:`structure_hash` to compare two comparisons.
        """
        return canonical_hash(self.describe())

    def structure(self) -> dict[str, Any]:
        """Return only the alignment decisions, with no per-run evidence."""
        return {
            "alignment_version": ALIGNMENT_VERSION,
            "alignment_confidence": self.confidence,
            "pairs": [
                {"status": pair.status, "identity": list(pair.identity)} for pair in self.pairs
            ],
        }

    def structure_hash(self) -> str:
        """Canonical hash of the decisions alone.

        This is the value a gate should compare: it is stable across event
        ids, stream assignment and the completion order of parallel branches,
        and changes only when the aligned shape of the run changes.
        """
        return canonical_hash(self.structure())


def _name_of(payload: Mapping[str, Any]) -> str | None:
    for key in _NAME_FIELDS:
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _arguments_of(payload: Mapping[str, Any]) -> Any:
    for key in ("arguments", "request"):
        if key in payload:
            return payload[key]
    return None


def build_graph(events: Recording | Iterable[Mapping[str, Any]]) -> InvocationGraph:
    """Derive the causal invocation graph of one run.

    Events are ordered with :func:`playback.order_events`, so the ordering is
    the same deterministic causal order the projection uses rather than wall
    clock. Any ordering failure is a :class:`playback.PlaybackError` and is
    allowed to propagate: an unorderable run cannot be aligned.
    """
    logical_branches: dict[str, tuple[str, ...]] = {}
    if isinstance(events, Recording):
        for invocation_id, path in events.logical_branches.items():
            if not isinstance(path, tuple):
                raise ValueError(
                    f"logical_branches[{invocation_id!r}] must be a tuple, got {type(path).__name__}"
                )
            if len(path) == 0:
                raise ValueError(
                    f"logical_branches[{invocation_id!r}] path must not be empty"
                )
        logical_branches = events.logical_branches
        events = events.events
    ordered = playback.order_events(events)

    # Map each event to the invocation that caused it, so an invocation's
    # parent is the nearest enclosing invocation in the causal chain.
    owner: dict[str, CausalPath] = {}
    invocations: list[Invocation] = []
    # Position of each invocation by its request event id, which is unique.
    position: dict[str, int] = {}
    by_invocation_id: dict[str, Invocation] = {}
    pending: dict[CausalPath, str] = {}
    # Pending invocations in request order, keyed by request event id.
    unresolved: dict[str, Invocation] = {}
    counters: dict[tuple[CausalPath, str, str | None], int] = defaultdict(int)
    group_streams: dict[tuple[CausalPath, str, str | None], set[str]] = defaultdict(set)
    group_members: dict[tuple[CausalPath, str, str | None], list[int]] = defaultdict(list)
    group_identities: dict[tuple[CausalPath, str, str | None], set[CausalPath]] = defaultdict(set)
    group_concurrent: set[tuple[CausalPath, str, str | None]] = set()
    gaps: list[str] = []

    for event in ordered:
        event_id = str(event["event_id"])
        event_type = str(event["type"])
        payload = event.get("payload") or {}
        parents = [str(parent) for parent in event.get("parent_event_ids") or []]

        # The enclosing invocation is the first parent that resolves to one.
        enclosing = _ROOT
        for parent in parents:
            if parent in owner:
                enclosing = owner[parent]
                break

        if event_type in _REQUEST_TYPES:
            kind = _REQUEST_TYPES[event_type]
            name = _name_of(payload)
            key = (enclosing, kind, name)
            # A group is concurrent when a new member starts while an earlier member is
            # still pending — i.e. the invocations overlap rather than chain sequentially.
            if key not in group_concurrent and _overlaps(group_identities[key], pending):
                group_concurrent.add(key)
            ordinal = counters[key]
            counters[key] += 1
            invocation_id = event.get("invocation_id")
            inv_id_str = str(invocation_id) if invocation_id is not None else None
            branch_path = logical_branches.get(inv_id_str) if inv_id_str else None
            if branch_path is not None:
                label = f"{kind}:{'/'.join(branch_path)}"
            else:
                label = f"{kind}:{name if name else '?'}#{ordinal}"
            identity = enclosing + (label,)
            invocation = Invocation(
                identity=identity,
                kind=kind,
                name=name,
                ordinal=ordinal,
                status="pending",
                event_id=event_id,
                invocation_id=str(invocation_id) if invocation_id is not None else None,
                arguments=_arguments_of(payload),
                parent=enclosing or None,
            )
            group_streams[key].add(str(event["stream_id"]))
            group_members[key].append(len(invocations))
            group_identities[key].add(identity)
            position[event_id] = len(invocations)
            invocations.append(invocation)
            unresolved[event_id] = invocation
            owner[event_id] = identity
            if invocation.invocation_id is not None:
                by_invocation_id[invocation.invocation_id] = invocation
            pending[identity] = event_id
            if name is None:
                gaps.append(f"{event_id}: {kind} invocation has no name")
            continue

        if event_type in _RESOLUTION_TYPES:
            kind, status = _RESOLUTION_TYPES[event_type]
            target = _resolve_target(unresolved.values(), by_invocation_id, event, enclosing, kind, owner)
            if target is None:
                gaps.append(f"{event_id}: {event_type} without a matching request")
                owner[event_id] = enclosing
                continue
            index = position[target.event_id]
            del unresolved[target.event_id]
            invocations[index] = _resolved(target, status, payload)
            if target.invocation_id is not None:
                by_invocation_id[target.invocation_id] = invocations[index]
            pending.pop(target.identity, None)
            owner[event_id] = target.identity
            continue

        # Any other event belongs to the enclosing invocation, so that nested
        # requests underneath it inherit the right parent.
        owner[event_id] = enclosing

    # Siblings that share a name but span streams, or that overlap in time
    # (a new one starts while a sibling is still pending), have no causal
    # order, so their ordinals are a deterministic tie-break rather than
    # an identity. Skip this for invocations that have an explicit branch
    # label from logical_branches — those are identified by name, not ordinal.
    for key, streams in group_streams.items():
        if len(streams) >= 2 or key in group_concurrent:
            for index in group_members[key]:
                inv = invocations[index]
                if inv.invocation_id and inv.invocation_id in logical_branches:
                    continue
                invocations[index] = replace(inv, concurrent=True)

    for identity in pending:
        gaps.append(f"{'/'.join(identity)}: invocation never resolved")

    if logical_branches:
        seen_inv_ids = {inv.invocation_id for inv in invocations if inv.invocation_id}
        unknown = set(logical_branches) - seen_inv_ids
        if unknown:
            raise ValueError(
                f"logical_branches references unknown invocation IDs: {sorted(unknown)}"
            )

    return InvocationGraph(
        tuple(invocations),
        tuple(gaps),
        {str(event["event_id"]): event for event in ordered},
        logical_branches,
    )


def _resolved(invocation: Invocation, status: str, payload: Mapping[str, Any]) -> Invocation:
    result = payload.get("result")
    if result is None:
        result = payload.get("response")  # model.completed carries "response"
    return replace(
        invocation,
        status=status,
        result=result,
        error=payload.get("error"),
    )


def _overlaps(identities: set[CausalPath], pending: Mapping[CausalPath, str]) -> bool:
    """Whether any of ``identities`` is pending, probing from the smaller side."""
    smaller, larger = sorted((identities, pending.keys()), key=len)
    return any(identity in larger for identity in smaller)


def _resolve_target(
    unresolved: Reversible[Invocation],
    by_invocation_id: Mapping[str, Invocation],
    event: Mapping[str, Any],
    enclosing: CausalPath,
    kind: str,
    owner: Mapping[str, CausalPath] | None = None,
) -> Invocation | None:
    """Find the pending invocation a resolution event closes.

    ``unresolved`` holds the pending invocations in request order.
    """
    invocation_id = event.get("invocation_id")
    parents = [str(p) for p in event.get("parent_event_ids") or []]
    if invocation_id is not None:
        candidate = by_invocation_id.get(str(invocation_id))
        if candidate is not None and candidate.status == "pending":
            # Verify at least one parent event is owned by this invocation.
            # If all parents belong to a different invocation, the resolution
            # event is causally disconnected from its own request (structural gap).
            if owner is not None and parents:
                parent_owners = {owner.get(p) for p in parents}
                if candidate.identity not in parent_owners:
                    return None
            return candidate
        if candidate is not None:
            return None
    # Fall back to the innermost pending invocation of the right kind on this
    # causal path, which is what the enclosing identity points at.
    for invocation in reversed(unresolved):
        if invocation.kind != kind:
            continue
        if invocation.identity == enclosing or invocation.parent == enclosing:
            if owner is not None and parents:
                parent_owners = {owner.get(p) for p in parents}
                if invocation.identity not in parent_owners:
                    continue
            return invocation
    return None


def align(baseline: InvocationGraph, candidate: InvocationGraph) -> Alignment:
    """Align two invocation graphs by logical identity.

    Returns every decision, including the ones that prevent a clean comparison.
    The result is ``partial`` when either side carries capture gaps, because an
    alignment computed from incomplete evidence cannot be trusted to be
    one-to-one even where it looks complete.
    """
    if not isinstance(baseline, InvocationGraph) or not isinstance(candidate, InvocationGraph):
        raise AlignmentError("align expects two InvocationGraph values")

    baseline_by_identity = baseline.by_identity
    candidate_by_identity = candidate.by_identity

    pairs: list[AlignedPair] = []
    identities = set(baseline_by_identity) | set(candidate_by_identity)
    rank = path_order(identities)
    identities = sorted(identities, key=lambda identity: (len(identity), rank[identity]))

    for identity in identities:
        left = baseline_by_identity.get(identity)
        right = candidate_by_identity.get(identity)
        if left is not None and right is not None:
            if not left.is_identifiable or not right.is_identifiable:
                pairs.append(
                    AlignedPair(
                        "ambiguous",
                        identity,
                        left,
                        right,
                        "invocation has no name, so identity cannot be established",
                    )
                )
            elif left.concurrent or right.concurrent:
                pairs.append(
                    AlignedPair(
                        "ambiguous",
                        identity,
                        left,
                        right,
                        "concurrent siblings share a name, so their order is not an identity",
                    )
                )
            elif left.kind != right.kind:
                pairs.append(
                    AlignedPair(
                        "ambiguous", identity, left, right, "kind differs at the same identity"
                    )
                )
            else:
                pairs.append(AlignedPair("matched", identity, left, right))
        elif left is not None:
            pairs.append(AlignedPair("missing", identity, left, None, "absent from the candidate run"))
        else:
            pairs.append(AlignedPair("extra", identity, None, right, "not present in the baseline run"))

    reasons_list = (
        [f"baseline: {gap}" for gap in baseline.gaps]
        + [f"candidate: {gap}" for gap in candidate.gaps]
    )

    # A declared branch present in one run but absent from the other is an
    # evidence gap: the candidate's branch structure differs from the baseline's
    # declared structure, so the alignment cannot be trusted to be exact.
    baseline_branch_paths = set(baseline.logical_branches.values())
    candidate_branch_paths = set(candidate.logical_branches.values())
    if baseline_branch_paths != candidate_branch_paths:
        only_baseline = baseline_branch_paths - candidate_branch_paths
        only_candidate = candidate_branch_paths - baseline_branch_paths
        for path in sorted(only_baseline):
            reasons_list.append(
                f"baseline declares branch {'/'.join(path)!r} absent from candidate"
            )
        for path in sorted(only_candidate):
            reasons_list.append(
                f"candidate declares branch {'/'.join(path)!r} absent from baseline"
            )

    reasons = tuple(reasons_list)
    return Alignment(tuple(pairs), partial=bool(reasons), reasons=reasons)
