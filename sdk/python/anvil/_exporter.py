"""Single-worker exporter with bounded resident bytes and explicit loss evidence."""

from __future__ import annotations

import json
import math
import os
import random
import threading
import time
import weakref
from collections import deque
from dataclasses import dataclass

from ._spool import Spool, SpoolError
from ._transport import (REQUEST_TIMEOUT_PER_MIB, SERVER_EVENT_OVERHEAD, CaptureError,
                         CaptureIncomplete, Transport, acknowledged, batch_path, retry_after,
                         scaled_timeout)
from ._types import _SEQUENCES, Event, Sequence, timestamp, uuid7


def encode(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode()


@dataclass(frozen=True)
class ExporterConfig:
    max_events: int = 2000
    max_bytes: int = 16 * 1024 * 1024
    batch_events: int = 500
    batch_bytes: int = 4 * 1024 * 1024
    request_timeout: float = 1.0
    max_attempts: int = 3
    max_retry_delay: float = 5.0
    #: Seconds per MiB of request body. An event batch request may take
    #: ``max(request_timeout, request_timeout_per_mib * MiB)``; 0 disables
    #: scaling, so every request gets ``request_timeout``.
    request_timeout_per_mib: float = REQUEST_TIMEOUT_PER_MIB

    def __post_init__(self) -> None:
        for value in (self.max_events, self.max_bytes, self.batch_events, self.batch_bytes, self.max_attempts):
            if type(value) is not int or value < 1:
                raise ValueError("exporter limits must be positive integers")
        if self.batch_events > 500 or not 1024 <= self.batch_bytes <= 4 * 1024 * 1024:
            raise ValueError("batch limits exceed the v1 contract")
        for value in (self.request_timeout, self.max_retry_delay):
            if not math.isfinite(value) or value <= 0:
                raise ValueError("exporter timeouts must be finite and positive")
        if not math.isfinite(self.request_timeout_per_mib) or self.request_timeout_per_mib < 0:
            raise ValueError("request_timeout_per_mib must be finite and nonnegative")

    def timeout_for(self, body_bytes: int) -> float:
        """The timeout for one event batch request with a body of ``body_bytes``.

        The server's ingest time grows with the batch, so the timeout does
        too; ``request_timeout`` is the floor, so a small request to an
        unresponsive server still fails as fast as before.
        """
        return scaled_timeout(self.request_timeout, self.request_timeout_per_mib, body_bytes)


@dataclass(frozen=True)
class ExportStatus:
    buffered_events: int
    buffered_bytes: int
    dropped_events: int
    failed_batches: int
    pending_gaps: int
    closed: bool

    @property
    def incomplete(self) -> bool:
        return bool(self.dropped_events or self.failed_batches or (self.closed and (self.buffered_events or self.pending_gaps)))


class _Refused(CaptureError):
    """Every attempt was answered 429 or 503, so the server stored none of the batch."""


# Statuses that mean the server refused the request before writing anything.
_REFUSALS = (429, 503)


@dataclass(frozen=True)
class _Entry:
    event: Event
    wire: bytes
    sequence: Sequence
    # True once event carries its wire sequence rather than its local one.
    numbered: bool = False


class _PendingGap:
    """A stream's pending ``capture.gap`` marker, kept as its fields alone.

    One is held per stream that has lost an event, so pending-gap memory
    grows with those streams (#520). The marker event and its wire bytes are
    built only when the marker is sent or spooled.
    """

    __slots__ = ("run_id", "stream_id", "event_id", "occurred_at", "trace_id", "span_id",
                 "invocation_id", "local", "after", "reason", "count", "sequence")

    def __init__(self, event: Event, reason: str, sequence: Sequence) -> None:
        self.run_id, self.stream_id = event["run_id"], event["stream_id"]
        self.event_id, self.occurred_at = uuid7(), timestamp()
        self.trace_id, self.span_id = event["trace_id"], event["span_id"]
        self.invocation_id = event["invocation_id"]
        # The marker's local sequence, and the local one of the event before the loss.
        self.local, self.after = sequence.next(), event["sequence"] - 1
        self.reason, self.count, self.sequence = reason, 1, sequence

    def entry(self) -> _Entry:
        """The marker at its local sequence, as the exporter sends or spools it."""
        event: Event = {
            "schema_version": "1", "event_id": self.event_id, "run_id": self.run_id,
            "stream_id": self.stream_id, "sequence": self.local, "type": "capture.gap",
            "occurred_at": self.occurred_at, "trace_id": self.trace_id, "span_id": self.span_id,
            "parent_event_ids": [], "invocation_id": self.invocation_id,
            "payload": {
                "after_sequence": self.after, "reason": self.reason,
                "expected_count": self.count, "redactions": [], "replay_safe": False,
            },
        }
        return _Entry(event, encode(event), self.sequence)


def _numbered(entry: _Entry) -> Event:
    """``entry``'s event at the next wire sequence of its stream.

    A gap marker's ``after_sequence`` names the event just before it on the
    wire, as the worker sends it, so the drain can keep it there.
    """
    sequence = entry.sequence.export_next()
    event: Event = {**entry.event, "sequence": sequence}
    if event["type"] == "capture.gap":
        event["payload"] = {**event["payload"], "after_sequence": sequence - 1}
    return event


def _in_stream_order(queued: list[_Entry], gaps: list[_Entry]) -> list[_Entry]:
    """``queued`` with each pending gap marker where its stream lost the event.

    A marker's local sequence was taken when its first event was dropped, so
    it goes ahead of the first queued event of its stream with a later local
    sequence, or after the stream's last queued event if none has one. A
    stream has at most one pending marker, so markers never compete.
    """
    ordered = list(queued)
    for gap in gaps:
        key = (gap.event["run_id"], gap.event["stream_id"])
        position = next(
            (index for index, entry in enumerate(ordered)
             if (entry.event["run_id"], entry.event["stream_id"]) == key
             and entry.event["sequence"] > gap.event["sequence"]),
            len(ordered))
        ordered.insert(position, gap)
    return ordered


#: Every live exporter, so a fork can give each a working copy in the child.
_EXPORTERS: weakref.WeakSet[Exporter] = weakref.WeakSet()


def _before_fork() -> None:
    # Hold every exporter's lock across the fork, so the child never inherits
    # a queue or counter halfway through an update.
    for exporter in list(_EXPORTERS):
        exporter._condition.acquire()


def _after_fork_in_parent() -> None:
    for exporter in list(_EXPORTERS):
        exporter._condition.release()


def _after_fork_in_child() -> None:
    # A thread can hold a sequence's lock at the fork outside any exporter
    # lock, as the worker does in release_export. That thread does not exist
    # here, and each update under the lock is one attribute store, so a fresh
    # lock leaves no update half done.
    for sequence in list(_SEQUENCES):
        sequence._lock = threading.Lock()
    for exporter in list(_EXPORTERS):
        exporter._restart_after_fork()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(before=_before_fork, after_in_parent=_after_fork_in_parent,
                        after_in_child=_after_fork_in_child)


class Exporter:
    def __init__(self, transport: Transport, config: ExporterConfig = ExporterConfig(),
                 spool: Spool | None = None, project_id: str | None = None) -> None:
        self._transport, self.config, self._spool = transport, config, spool
        self._project_id = project_id
        self._condition = threading.Condition()
        self._queue: deque[_Entry] = deque()
        self._gaps: dict[tuple[str, str], _PendingGap] = {}
        self._events = self._bytes = self._dropped = self._failed = 0
        # Gap markers close() handed to the spool: still not on the server.
        self._spooled_gaps = 0
        self._active = False
        # The worker's current batch, gap marker or events, until close()
        # hands it to the spool.
        self._in_flight: list[_Entry] = []
        self._closed = False
        # close() calls writing the records they took to the spool, outside
        # the lock; the worker's late marker, taken from _gaps before it
        # waits, waits for them, so it follows.
        self._spooling = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._work, name="anvil-exporter", daemon=True)
        self._thread.start()
        _EXPORTERS.add(self)

    def _restart_after_fork(self) -> None:
        """Give a forked child its own empty exporter with a running worker.

        A fork copies only the calling thread, so the child has no worker.
        Everything queued before the fork is the parent's to send: sending it
        from the child too would deliver it twice.
        """
        self._condition = threading.Condition()
        self._queue.clear()
        self._gaps.clear()
        # The parent's worker may have had a batch on the wire; it is the
        # parent's too, and the child's close() would otherwise spool it.
        self._in_flight = []
        self._events = self._bytes = self._dropped = self._failed = self._spooled_gaps = 0
        self._active = False
        self._spooling = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._work, name="anvil-exporter", daemon=True)
        if not self._closed:
            self._thread.start()

    @property
    def status(self) -> ExportStatus:
        with self._condition:
            return ExportStatus(self._events, self._bytes, self._dropped, self._failed,
                                len(self._gaps) + self._spooled_gaps, self._closed)

    def _gap(self, event: Event, reason: str, sequence: Sequence) -> None:
        self._dropped += 1
        key = (event["run_id"], event["stream_id"])
        pending = self._gaps.get(key)
        if pending is not None:
            pending.count += 1
        else:
            # Every stream that loses an event gets a marker of its own,
            # however many others are pending: without one, its surviving
            # events reach the server contiguous, and the run seals complete
            # (#518). Folding it into another stream's marker would tie its
            # loss record to that stream's, which the server may reject (#520).
            self._gaps[key] = _PendingGap(event, reason, sequence)
        self._condition.notify_all()

    def _requeue_gap(self, gap: _PendingGap) -> None:
        """Put back a gap marker the server refused, merged into any newer one for its stream."""
        key = (gap.run_id, gap.stream_id)
        newer = self._gaps.get(key)
        if newer is not None:
            newer.count += gap.count
            gap = newer
        self._gaps[key] = gap
        self._condition.notify_all()

    def submit(self, event: Event, sequence: Sequence) -> bool:
        # Serialize first so callers cannot mutate queued evidence after admission.
        wire = encode(event)
        snapshot: Event = json.loads(wire)
        with self._condition:
            if self._closed:
                raise CaptureError("capture exporter is closed")
            if len(wire) + SERVER_EVENT_OVERHEAD > 256 * 1024 or len(wire) + 13 > self.config.batch_bytes:
                self._gap(snapshot, "size_limit", sequence)
                return False
            if self._events >= self.config.max_events or self._bytes + len(wire) > self.config.max_bytes:
                self._gap(snapshot, "buffer_overflow", sequence)
                return False
            self._queue.append(_Entry(snapshot, wire, sequence))
            self._events += 1
            self._bytes += len(wire)
            self._condition.notify_all()
            return True

    def flush(self, timeout: float = 5.0) -> None:
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("flush timeout must be finite and nonnegative")
        deadline = time.monotonic() + timeout
        with self._condition:
            while self._queue or self._gaps or self._active:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or self._stop.is_set():
                    raise CaptureIncomplete("capture flush did not drain before deadline")
                self._condition.wait(remaining)
            if self._dropped or self._failed:
                raise CaptureIncomplete("capture incomplete: events were lost or rejected")

    def close(self, timeout: float = 5.0) -> None:
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError("close timeout must be finite and nonnegative")
        deadline = time.monotonic() + timeout
        with self._condition:
            self._closed = True
        try:
            self.flush(timeout)
        finally:
            self._stop.set()
            with self._condition:
                self._condition.notify_all()
            self._thread.join(max(0.0, deadline - time.monotonic()))
            self._spool_queued()

    def _spool_queued(self) -> None:
        """Hand every event and gap marker still unsent at close to the spool, if one is configured.

        The worker has stopped, so nothing else will send them, and the process
        may exit next. They still count as buffered events and pending gaps:
        the server never received them.

        A batch the worker still has in flight, events or a gap marker, is
        spooled first, so the spool keeps each run's events in sequence order:
        the queued events follow it, and a drain that sent them first would be
        answered 409. Spooling it here, rather than when its request finally
        fails, also keeps it if the process exits before then. The worker then
        spools it no more; if its request fails, the worker spools the gap
        marker it records for it, after the stream's other records (#518).

        Each pending gap marker is spooled where its stream lost the event:
        ahead of the first queued event of its stream captured after it, or
        after the stream's last event if none was. Without it, a drain would
        deliver the survivors as a complete stream (issue #507).

        The records are taken and numbered under the exporter lock but written
        outside it, so status, emit and fork never wait for spool I/O. The
        worker's late marker waits until they are written (#520).
        """
        if self._spool is None:
            return
        with self._condition:
            gaps = [gap.entry() for gap in self._gaps.values()]
            entries = self._in_flight + _in_stream_order(list(self._queue), gaps)
            self._spooled_gaps += len(gaps) + sum(
                entry.event["type"] == "capture.gap" for entry in self._in_flight)
            self._in_flight = []
            self._queue.clear()
            self._gaps.clear()
            # Each event is spooled with the wire sequence the worker gave it,
            # or would have given it next, never its local one: gap markers
            # consume local numbers, so those have holes the server refuses.
            # The worker numbers a batch only under this lock, so a batch is
            # either wholly numbered here or not at all. One it numbers after
            # this is never sent: _stop is already set.
            events = [entry.event if entry.numbered else _numbered(entry) for entry in entries]
            self._spooling += 1
        try:
            for event in events:
                self._persist(event)
        finally:
            with self._condition:
                self._spooling -= 1
                self._condition.notify_all()

    def _persist(self, event: Event) -> None:
        """Best-effort hand-off to the optional crash-recovery spool.

        A spool failure is never allowed to become a capture failure: the
        event is already lost from the server's point of view, and raising
        here would only replace a recorded gap with an exception.
        """
        if self._spool is None:
            return
        try:
            self._spool.store(event)
        except (SpoolError, OSError):
            return

    def _send(self, entries: list[_Entry]) -> None:
        body = b'{"events":[' + b",".join(e.wire for e in entries) + b"]}"
        key = uuid7()
        # Stays true only while every attempt got a refusal response; any
        # transport error or other status leaves the outcome ambiguous.
        refused = True
        timeout = self.config.timeout_for(len(body))
        for attempt in range(self.config.max_attempts):
            if self._stop.is_set():
                raise CaptureIncomplete("capture export stopped")
            try:
                response = self._transport.post(
                    batch_path(entries[0].event["run_id"], self._project_id),
                    body, key, timeout,
                )
            except CaptureError:
                if attempt + 1 == self.config.max_attempts:
                    raise
                refused = False
                delay = min(self.config.max_retry_delay, 0.1 * 2**attempt)
            else:
                if response.status != 429 and response.status < 500:
                    acknowledged(response, len(entries))
                    return
                refused = refused and response.status in _REFUSALS
                failure = _Refused if refused else CaptureError
                if attempt + 1 == self.config.max_attempts:
                    raise failure("capture retry budget exhausted")
                delay = max(retry_after(response.headers), 0.1 * 2**attempt + random.uniform(0, 0.05))
                if delay > self.config.max_retry_delay:
                    raise failure("Retry-After exceeds capture retry budget")
            if self._stop.wait(delay):
                raise CaptureIncomplete("capture export stopped")

    def _work(self) -> None:
        while not self._stop.is_set():
            with self._condition:
                self._condition.wait_for(lambda: self._queue or self._gaps or self._stop.is_set())
                if self._stop.is_set():
                    return
                control = not self._queue
                gap: _PendingGap | None = None
                if control:
                    gap = self._gaps.pop(next(iter(self._gaps)))
                    entries = [gap.entry()]
                else:
                    entries = [self._queue.popleft()]
                    size = len(entries[0].wire) + 13 + SERVER_EVENT_OVERHEAD
                    while self._queue and len(entries) < self.config.batch_events:
                        candidate = self._queue[0]
                        if (
                            candidate.event["run_id"] != entries[0].event["run_id"]
                            or candidate.event["stream_id"] != entries[0].event["stream_id"]
                        ):
                            break
                        added = len(candidate.wire) + 1 + SERVER_EVENT_OVERHEAD
                        if size + added > self.config.batch_bytes:
                            break
                        entries.append(self._queue.popleft())
                        size += added
                self._active = True
                self._in_flight = entries
            backoff = False
            sending: list[_Entry] = []
            try:
                # Numbered under the lock, so close() sees this batch either
                # before any of it has a wire sequence or after all of it has.
                with self._condition:
                    for entry in entries:
                        event: Event = {**entry.event, "sequence": entry.sequence.export_next()}
                        if control:
                            event["payload"] = {**event["payload"], "after_sequence": event["sequence"] - 1}
                        sending.append(_Entry(event, encode(event), entry.sequence, True))
                    if self._in_flight:
                        # Not yet taken by close(), which spools it as sent.
                        self._in_flight = sending
                self._send(sending)
            except Exception as error:
                # Any failure, including one from a custom transport outside
                # the CaptureError hierarchy, costs this batch only: the
                # exporter thread must survive to deliver later events.
                refused = isinstance(error, _Refused)
                if refused:
                    # The server stored nothing, so its numbers go back to the
                    # stream; otherwise the gap and every later event would
                    # leave a hole the server rejects with 409.
                    entries[0].sequence.release_export(sending[0].event["sequence"])
                with self._condition:
                    # Empty if close() already spooled this batch. Cleared
                    # in this same locked block, so close() cannot spool
                    # it again after the worker has.
                    unspooled, self._in_flight = self._in_flight, []
                    if control and refused:
                        # Dropping a refused marker would let later events be
                        # stored with nothing recording the loss (ADR 0003).
                        # Nothing is lost yet, so it is not a failed batch.
                        # One close() already spooled is not queued again.
                        if unspooled and gap is not None:
                            self._requeue_gap(gap)
                        backoff = True
                    elif control:
                        # The server may never have stored the marker, so it
                        # is spooled rather than dropped: otherwise a drain
                        # would deliver the stream with nothing recording the
                        # loss. It is spooled at the wire sequence it was sent at.
                        if unspooled:
                            self._persist(unspooled[0].event if unspooled[0].numbered
                                          else _numbered(unspooled[0]))
                            if self._spool is not None:
                                # Spooled, not delivered: it stays pending,
                                # as a marker close() spools does.
                                self._spooled_gaps += 1
                    else:
                        # Every entry was given a wire sequence unless numbering
                        # itself failed part-way; the rest keep their local one.
                        unsent = [entry.event for entry in entries[len(sending):]]
                        for spooled, entry in zip([e.event for e in sending] + unsent, entries):
                            # Spooled evidence survives this process; the gap
                            # still stands, because the server has not accepted
                            # the event and may never be given it. It is spooled
                            # with the wire sequence it was sent at, not its
                            # local one: gap markers consume local numbers, so
                            # those have holes the server would refuse.
                            if unspooled:
                                self._persist(spooled)
                            self._gap(entry.event, "exporter_failure", entry.sequence)
                        if not unspooled:
                            # close() spooled this batch, and every marker
                            # then pending, before its request failed; nothing
                            # else will spool the marker just recorded for it
                            # (#518). It follows the stream's spooled events:
                            # close() may still be writing them (#520). It is
                            # taken in this same locked block that recorded it,
                            # so no other close() can spool it while this one
                            # waits; until written it counts as spooled, so
                            # status still reports it pending.
                            late = self._gaps.pop((entries[0].event["run_id"],
                                                   entries[0].event["stream_id"]), None)
                            if late is not None:
                                self._spooled_gaps += 1
                                self._condition.wait_for(lambda: not self._spooling)
                                self._persist(_numbered(late.entry()))
                    if not backoff:
                        self._failed += 1
            finally:
                with self._condition:
                    if not control:
                        self._events -= len(entries)
                        self._bytes -= sum(len(e.wire) for e in entries)
                    self._active = False
                    self._in_flight = []
                    self._condition.notify_all()
            if backoff:
                self._stop.wait(self.config.max_retry_delay)
