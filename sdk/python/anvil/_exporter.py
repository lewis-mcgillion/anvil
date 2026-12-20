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
from ._transport import (REQUEST_TIMEOUT_PER_MIB, CaptureError, CaptureIncomplete, Transport,
                         acknowledged, batch_path, retry_after, scaled_timeout)
from ._types import Event, Sequence, timestamp, uuid7


#: Bytes the server may count per event beyond its SDK encoding. The server
#: measures each event as its own re-serialization, which adds
#: ``"replay_safe":false`` (20 bytes) and microsecond timestamps (3 bytes); it
#: writes text unescaped, so a payload never grows. The rest is headroom.
SERVER_EVENT_OVERHEAD = 64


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
    # A gap marker's: ids of the lost events it counts that are in the spool.
    # A drain resolves the gap if it delivers them and they are all it counts.
    covers: tuple[str, ...] = ()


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
        self._gaps: dict[tuple[str, str], _Entry] = {}
        self._events = self._bytes = self._dropped = self._failed = 0
        # Gap markers close() handed to the spool: still not on the server.
        self._spooled_gaps = 0
        # Ids of in-flight events close() spooled, so a gap the worker
        # records for them afterwards can name them.
        self._spooled_at_close: set[str] = set()
        self._reset_resolution()
        self._active = False
        # The worker's current batch, gap marker or events, until close()
        # hands it to the spool.
        self._in_flight: list[_Entry] = []
        self._closed = False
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
        self._spooled_at_close = set()
        self._reset_resolution()
        self._active = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._work, name="anvil-exporter", daemon=True)
        if not self._closed:
            self._thread.start()

    @property
    def status(self) -> ExportStatus:
        with self._condition:
            return ExportStatus(self._events, self._bytes, self._dropped, self._failed,
                                len(self._gaps) + self._spooled_gaps, self._closed)

    def _reset_resolution(self) -> None:
        # A spooled gap marker is stored unresolvable; once close() has
        # spooled everything, and only if the spool kept every event this
        # exporter handed it, each one is marked resolvable. A marker that
        # cannot be marked, say on a full disk, is sent: every failure leaves
        # the gap (issue #514).
        self._resolution = threading.Lock()
        # The spool did not keep an event, of any run or stream, that no gap
        # counts. The drain renumbers each stream over a resolved gap, so
        # nothing would show that loss; like Spool._revoke for a corrupt or
        # expired record, it makes every marker this exporter spools stay.
        self._unkept = False
        # Spooled markers with covers, not yet marked resolvable.
        self._unmarked: list[tuple[str, tuple[str, ...]]] = []
        self._close_spooled = False

    def _mark_resolvable(self) -> None:
        """Once close() has spooled everything, let a drain resolve each marker, unless any event was lost."""
        with self._resolution:
            if not self._close_spooled or self._spool is None or self._unkept:
                return
            unmarked, self._unmarked = self._unmarked, []
            for event_id, covers in unmarked:
                try:
                    self._spool.mark_resolvable(event_id, covers)
                except (SpoolError, OSError):
                    continue

    def _gap(self, event: Event, reason: str, sequence: Sequence, spooled: bool = False) -> None:
        """Count ``event`` as lost in its stream's pending marker; ``spooled`` if it is in the spool."""
        self._dropped += 1
        key = (event["run_id"], event["stream_id"])
        covers = (event["event_id"],) if spooled else ()
        if key in self._gaps:
            previous = self._gaps[key].event
            count = previous["payload"]["expected_count"]
            if not isinstance(count, int):
                raise AssertionError("invalid internal gap count")
            previous["payload"]["expected_count"] = count + 1
            self._gaps[key] = _Entry(previous, encode(previous), sequence,
                                     covers=self._gaps[key].covers + covers)
        elif len(self._gaps) < min(self.config.max_events, 128):
            gap: Event = {
                **event, "event_id": uuid7(), "occurred_at": timestamp(), "sequence": sequence.next(),
                "type": "capture.gap", "parent_event_ids": [],
                "payload": {
                    "after_sequence": event["sequence"] - 1, "reason": reason,
                    "expected_count": 1, "redactions": [], "replay_safe": False,
                },
            }
            self._gaps[key] = _Entry(gap, encode(gap), sequence, covers=covers)
        self._condition.notify_all()

    def _requeue_gap(self, entry: _Entry) -> None:
        """Put back a gap marker the server refused, merged into any newer one for its stream.

        A newer marker counts only drops that ``submit`` refused, which are
        never spooled, so the merged one is never resolvable; it keeps the
        newer marker's covers.
        """
        key = (entry.event["run_id"], entry.event["stream_id"])
        newer = self._gaps.get(key)
        if newer is not None:
            count, extra = newer.event["payload"]["expected_count"], entry.event["payload"]["expected_count"]
            if not isinstance(count, int) or not isinstance(extra, int):
                raise AssertionError("invalid internal gap count")
            newer.event["payload"]["expected_count"] = count + extra
            entry = newer
        self._gaps[key] = entry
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
        spools it no more; if the request then fails, the worker spools the
        gap marker it records for the batch, as nothing else will (#514).

        Each pending gap marker is spooled where its stream lost the event:
        ahead of the first queued event of its stream captured after it, or
        after the stream's last event if none was. Without it, a drain would
        deliver the survivors as a complete stream (issue #507).
        """
        if self._spool is None:
            return
        with self._condition:
            gaps = list(self._gaps.values())
            flying = len(self._in_flight)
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
            events = [(entry.event if entry.numbered else _numbered(entry), entry.covers)
                      for entry in entries]
            # The in-flight batch is spooled under the lock, so if its request
            # fails afterwards, the worker's gap marker can name what was kept.
            self._spooled_at_close.update(
                event["event_id"] for event, covers in events[:flying] if self._persist(event, covers))
        for event, covers in events[flying:]:
            self._persist(event, covers)
        # Every event close() could spool is now in the spool or known lost.
        with self._resolution:
            self._close_spooled = True
        self._mark_resolvable()

    def _persist(self, event: Event, covers: tuple[str, ...] = ()) -> bool:
        """Best-effort hand-off to the optional crash-recovery spool.

        A spool failure is never allowed to become a capture failure: the
        event is already lost from the server's point of view, and raising
        here would only replace a recorded gap with an exception.
        """
        if self._spool is None:
            return False
        try:
            # Stored unresolvable: only _mark_resolvable, once close() has
            # spooled everything and nothing was lost, lets a drain resolve it.
            kept = self._spool.store(event)
        except (SpoolError, OSError):
            kept = False
        with self._resolution:
            if not kept:
                # Lost with no gap that names it, so no marker, of any run or
                # stream, may be resolved: nothing would show the loss.
                self._unkept = True
            elif event["type"] == "capture.gap" and covers:
                self._unmarked.append((event["event_id"], covers))
        return kept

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
                if control:
                    key = next(iter(self._gaps))
                    entries = [self._gaps.pop(key)]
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
                        sending.append(_Entry(event, encode(event), entry.sequence, True, entry.covers))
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
                        if unspooled:
                            self._requeue_gap(entries[0])
                        backoff = True
                    elif control:
                        # The server may never have stored the marker, so it
                        # is spooled rather than dropped: otherwise a drain
                        # would deliver the stream with nothing recording the
                        # loss. It is spooled at the wire sequence it was sent at.
                        if unspooled:
                            self._persist(unspooled[0].event if unspooled[0].numbered
                                          else _numbered(unspooled[0]), unspooled[0].covers)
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
                            kept = (self._persist(spooled) if unspooled
                                    else entry.event["event_id"] in self._spooled_at_close)
                            self._gap(entry.event, "exporter_failure", entry.sequence, kept)
                        if not unspooled:
                            # close() spooled this batch, and every marker
                            # then pending, before it failed: nothing else
                            # will spool this one (issue #514).
                            late = self._gaps.pop((entries[0].event["run_id"],
                                                   entries[0].event["stream_id"]), None)
                            if late is not None:
                                self._persist(_numbered(late), late.covers)
                                self._spooled_gaps += 1
                                self._mark_resolvable()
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
