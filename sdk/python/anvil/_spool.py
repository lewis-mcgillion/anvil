# Copyright 2026 Anvil contributors
# SPDX-License-Identifier: Apache-2.0
"""Opt-in crash-recovery spool for already-redacted events (ANVIL-022).

The exporter holds events in memory, so a process that dies takes its
unexported evidence with it. This is the optional answer: a small on-disk
queue that survives the crash and can be drained by the next process.

Putting capture evidence on disk is a privacy decision, not a reliability
one, so it is off unless a caller asks for it and is constrained in four
ways:

* **Only redacted events are ever written.** Every payload that has been
  through :class:`~anvil._redaction.RedactionPolicy` carries a ``redactions``
  list and a ``replay_safe`` flag. A record without them is refused, so a raw
  payload cannot reach the disk even by mistake — the check is structural
  rather than a reminder in a docstring.
* **The spool is private.** The directory is created `0o700` and files
  `0o600`, and a directory that is a symlink, is not a directory, or is
  readable by anyone else is refused rather than tightened: something else
  created it, and silently taking it over is how one process writes its
  evidence into another's.
* **It is bounded.** Files and bytes are capped, and a full spool refuses new
  records instead of evicting old ones. A spool that evicts is a spool that
  decides which evidence to lose.
* **It expires.** A record older than the configured age is deleted
  unread. Capture evidence that nobody recovered is not worth keeping on a
  developer's laptop indefinitely.

Corruption is expected, because the interesting case is a process killed
mid-write. Every record is a single line with the SHA-256 of its own event
bytes, so a truncated tail, a partial write or any edit fails the digest and
the record is dropped. A corrupt record is counted and deleted; it is never
yielded, never retried and never quoted in an error message, because the
bytes that failed to parse are exactly the bytes nobody has validated.

Errors, cancellation and cleanup: every file handle is opened in a ``with``
block, writes are ``fsync``-ed and renamed into place, so a crash leaves
either a complete record or a temporary file that recovery deletes. Draining
deletes each record only after the server has acknowledged it, so a crash
mid-drain re-sends rather than loses; the server's idempotency key makes that
safe. :meth:`Spool.drain` stops at the first transport failure and leaves
everything it has not confirmed.

A ``capture.gap`` record may name the spooled events it counts
(``resolves``, bound to the record's digest). The drain resolves such a gap,
deleting it unsent, only once the server has acknowledged every one of them
in that drain and they are all the events it counts (issue #514). Otherwise
it is sent like any record. Any record deleted without being delivered
(corrupt, expired or rejected) first strips ``resolves`` from the markers it
could belong to, so a loss the spool did not record as a gap still sends it.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

from ._transport import (REQUEST_TIMEOUT_PER_MIB, CaptureError, CaptureRejected, Transport,
                         acknowledged, batch_path, scaled_timeout)
from ._types import check_uuid7, uuid7

__all__ = ["SPOOL_VERSION", "SpoolConfig", "SpoolStatus", "SpoolError", "Spool"]

SPOOL_VERSION = "1"

_RECORD_SUFFIX = ".event.json"
_TEMP_SUFFIX = ".partial"
_MAX_RECORD_BYTES = 256 * 1024
_MAX_BATCH_BYTES = 4 * 1024 * 1024


def _resolves_digest(digest: str, resolves: list[str]) -> str:
    """Binds a gap's ``resolves`` to its record, so an edit to either unbinds it."""
    return hashlib.sha256(json.dumps([digest, resolves], separators=(",", ":")).encode()).hexdigest()


def _record(body: bytes, resolves: list[str]) -> bytes:
    """One spool line: the event bytes with their own SHA-256, and any events a gap counts."""
    digest = hashlib.sha256(body).hexdigest()
    record: dict[str, object] = {
        "spool_version": SPOOL_VERSION,
        "sha256": digest,
        "event": json.loads(body),
    }
    if resolves:
        # Outside the event and its digest, so a reader that predates it
        # still reads the record, and sends the gap. A reader that knows it
        # trusts it only with a matching resolves_sha256.
        record["resolves"] = resolves
        record["resolves_sha256"] = _resolves_digest(digest, resolves)
    return json.dumps(record, ensure_ascii=True, separators=(",", ":")).encode() + b"\n"


def _resolvable(event: dict, resolves: frozenset[str]) -> bool:
    """Whether ``resolves`` names every event the gap ``event`` counts."""
    payload = event.get("payload")
    return (event.get("type") == "capture.gap" and isinstance(payload, dict)
            and payload.get("expected_count") == len(resolves))


class SpoolError(CaptureError):
    """The spool could not be used. Messages never include record contents."""


@dataclass(frozen=True)
class SpoolConfig:
    """Where the spool lives and how much it may keep."""

    directory: Path
    max_bytes: int = 8 * 1024 * 1024
    max_records: int = 1024
    max_age_seconds: float = 24 * 60 * 60

    def __post_init__(self) -> None:
        if type(self.max_bytes) is not int or self.max_bytes < 1:
            raise ValueError("spool max_bytes must be a positive integer")
        if type(self.max_records) is not int or self.max_records < 1:
            raise ValueError("spool max_records must be a positive integer")
        if not isinstance(self.max_age_seconds, (int, float)) or self.max_age_seconds <= 0:
            raise ValueError("spool max_age_seconds must be positive")
        object.__setattr__(self, "directory", Path(self.directory))


@dataclass(frozen=True)
class SpoolStatus:
    """What the spool holds, and what it has refused or thrown away."""

    records: int
    bytes: int
    refused: int
    corrupt: int
    expired: int
    drained: int
    rejected: int = 0
    #: Gaps deleted unsent because the drain delivered every event they count.
    resolved: int = 0

    @property
    def incomplete(self) -> bool:
        """Whether evidence was lost rather than merely delayed."""
        return bool(self.refused or self.corrupt or self.expired or self.rejected)


class Spool:
    """A bounded, private, self-expiring queue of redacted events."""

    def __init__(self, config: SpoolConfig) -> None:
        self.config = config
        self._refused = self._corrupt = self._expired = self._drained = self._rejected = 0
        self._resolved = 0
        # Gap markers this instance stored, so mark_resolvable can find them.
        self._stored_gaps: dict[str, Path] = {}
        self._prepare()

    # -- directory ---------------------------------------------------------

    def _prepare(self) -> None:
        directory = self.config.directory
        if directory.is_symlink():
            raise SpoolError("spool directory must not be a symlink")
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as error:
            raise SpoolError(f"spool directory unusable: {type(error).__name__}") from None
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise SpoolError("spool path is not a directory")
        if info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            # Pre-existing and shared: refuse rather than tighten, because
            # something else made it and may still be using it.
            raise SpoolError("spool directory is accessible to other users")

    # -- writing -----------------------------------------------------------

    def store(self, event: dict, *, resolves: Iterable[str] = ()) -> bool:
        """Persist one already-redacted event. ``False`` means it was refused.

        ``resolves`` names, for a ``capture.gap`` marker, the event ids of the
        lost events it counts that are already in the spool. Give it only if
        no other event of the marker's stream was lost without a gap; the
        exporter stores markers without it and calls :meth:`mark_resolvable`
        once it knows that.

        The caller treats a refusal exactly as it treats a dropped event: as a
        gap. Nothing here raises for a full spool, because a full spool is an
        expected state and not a programming error.
        """
        payload = event.get("payload")
        if not isinstance(payload, dict) or "redactions" not in payload \
                or "replay_safe" not in payload:
            # Structural proof that only post-redaction events are written.
            self._refused += 1
            raise SpoolError("the spool accepts only redacted capture events")

        try:
            body = json.dumps(event, ensure_ascii=True, separators=(",", ":"),
                              allow_nan=False).encode()
        except (TypeError, ValueError):
            self._refused += 1
            raise SpoolError("spooled event is not finite JSON") from None

        if len(body) > _MAX_RECORD_BYTES:
            self._refused += 1
            return False

        record = _record(body, list(resolves))

        self.expire()
        held_records, held_bytes = self._usage()
        if held_records >= self.config.max_records \
                or held_bytes + len(record) > self.config.max_bytes:
            self._refused += 1
            return False

        path = self._write(record)
        if path is None:
            return False
        if event.get("type") == "capture.gap" and isinstance(event.get("event_id"), str):
            self._stored_gaps[event["event_id"]] = path
        return True

    def mark_resolvable(self, event_id: str, resolves: Iterable[str]) -> bool:
        """Let a drain resolve the gap marker ``event_id`` this spool stored once it delivers ``resolves``.

        The caller asserts that ``resolves`` are the spooled events the marker
        counts and that no other event of its stream was lost. Written last,
        after every event of the stream, so a failure here (a full disk, say)
        leaves the marker to be sent. ``False`` means it was not marked.
        """
        path = self._stored_gaps.get(event_id)
        ids = sorted(set(resolves))
        if path is None or not ids:
            return False
        read = self._read(path)
        if read is None or read[0].get("event_id") != event_id:
            return False
        return self._rewrite(path, read[0], frozenset(ids))

    def _write(self, record: bytes) -> Path | None:
        directory = self.config.directory
        handle, temporary = tempfile.mkstemp(dir=directory, suffix=_TEMP_SUFFIX)
        path = Path(temporary)
        try:
            with os.fdopen(handle, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(record)
                stream.flush()
                os.fsync(stream.fileno())
            # Named after the write so a reader never sees a partial record
            # under a name it would try to read.
            final = directory / f"{time.time_ns():020d}-{uuid7()}{_RECORD_SUFFIX}"
            path.replace(final)
            self._sync_directory()
            return final
        except OSError:
            path.unlink(missing_ok=True)
            self._refused += 1
            return None

    def _rewrite(self, path: Path, event: dict, resolves: frozenset[str]) -> bool:
        """Replace one record's event in place, keeping its name, order and age."""
        body = json.dumps(event, ensure_ascii=True, separators=(",", ":"),
                          allow_nan=False).encode()
        try:
            handle, temporary = tempfile.mkstemp(dir=self.config.directory, suffix=_TEMP_SUFFIX)
        except OSError:
            return False
        replacement = Path(temporary)
        try:
            info = path.lstat()
            with os.fdopen(handle, "wb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(_record(body, sorted(resolves)))
                stream.flush()
                os.fsync(stream.fileno())
            # Expiry reads the age from the mtime, so renumbering must not
            # extend how long the evidence stays on disk.
            os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
            replacement.replace(path)
            self._sync_directory()
            return True
        except OSError:
            replacement.unlink(missing_ok=True)
            return False

    def _sync_directory(self) -> None:
        try:
            descriptor = os.open(self.config.directory, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(descriptor)
        except OSError:
            pass
        finally:
            os.close(descriptor)

    # -- reading -----------------------------------------------------------

    def _records(self) -> list[Path]:
        try:
            entries = sorted(self.config.directory.iterdir())
        except OSError:
            return []
        return [path for path in entries if path.name.endswith(_RECORD_SUFFIX)]

    def _usage(self) -> tuple[int, int]:
        total = 0
        paths = self._records()
        for path in paths:
            try:
                total += path.lstat().st_size
            except OSError:
                continue
        return len(paths), total

    def expire(self) -> int:
        """Delete records older than the configured age. Returns the count.

        An expired record may be an event a spooled gap marker's stream lost,
        so every surviving marker stops being resolvable first; if that
        cannot be written, nothing is deleted this time.
        """
        cutoff = time.time() - self.config.max_age_seconds
        expired = []
        for path in self._records():
            try:
                if path.lstat().st_mtime < cutoff:
                    expired.append(path)
            except OSError:
                continue
        if not expired or not self._revoke(exclude=frozenset(expired)):
            return 0
        for path in expired:
            path.unlink(missing_ok=True)
        self._expired += len(expired)
        return len(expired)

    def _revoke(self, *, exclude: frozenset[Path] = frozenset(),
                stream: tuple[object, object] | None = None) -> bool:
        """Strip ``resolves`` from every marker (of ``stream``) on disk; ``False`` if one stays."""
        revoked = True
        for path in self._records():
            if path in exclude:
                continue
            read = self._read(path)
            if read is None or not read[1]:
                continue
            event = read[0]
            if stream is not None and (event.get("run_id"), event.get("stream_id")) != stream:
                continue
            revoked = self._rewrite(path, event, frozenset()) and revoked
        return revoked

    def recover(self) -> Iterator[tuple[Path, dict]]:
        """Yield ``(path, event)`` for every intact record, oldest first.

        Expired records are deleted first and never yielded. A record that
        fails any check — unreadable, not a regular file, oversized, not one
        line of JSON, wrong version, wrong digest, or not a redacted event —
        is counted, deleted and skipped. The caller deletes a yielded record
        once it has been accepted somewhere else.
        """
        for path, event, _ in self._recovered():
            yield path, event

    def _recovered(self) -> Iterator[tuple[Path, dict, frozenset[str]]]:
        """:meth:`recover`, with the events each record's gap counts."""
        self.expire()
        self._cleanup_temporaries()
        intact, corrupt = [], []
        for path in self._records():
            read = self._read(path)
            if read is None:
                corrupt.append(path)
            else:
                intact.append((path, *read))
        if corrupt:
            self._corrupt += len(corrupt)
            # Unreadable, so its stream is unknown: no marker may be resolved
            # over it. One left resolvable on disk keeps the corrupt record
            # too, so the next reader finds it again.
            if self._revoke(exclude=frozenset(corrupt)):
                for path in corrupt:
                    path.unlink(missing_ok=True)
            intact = [(path, event, frozenset()) for path, event, _ in intact]
        yield from intact

    def _read(self, path: Path) -> tuple[dict, frozenset[str]] | None:
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_RECORD_BYTES * 2:
                return None
            with path.open("rb") as stream:
                raw = stream.read(_MAX_RECORD_BYTES * 2 + 1)
        except OSError:
            return None
        if len(raw) > _MAX_RECORD_BYTES * 2 or not raw.endswith(b"\n"):
            # A missing newline is a write that did not finish.
            return None
        try:
            record = json.loads(raw)
        except ValueError:
            return None
        if not isinstance(record, dict) or record.get("spool_version") != SPOOL_VERSION:
            return None
        event, digest = record.get("event"), record.get("sha256")
        if not isinstance(event, dict) or not isinstance(digest, str):
            return None
        try:
            body = json.dumps(event, ensure_ascii=True, separators=(",", ":"),
                              allow_nan=False).encode()
        except (TypeError, ValueError):
            return None
        if hashlib.sha256(body).hexdigest() != digest:
            return None
        payload = event.get("payload")
        if not isinstance(payload, dict) or "redactions" not in payload:
            return None
        resolves = record.get("resolves", [])
        if not isinstance(resolves, list) or not all(isinstance(item, str) for item in resolves) \
                or record.get("resolves_sha256") != _resolves_digest(digest, resolves):
            # Not evidence that the gap's events were spooled: send the gap.
            resolves = []
        return event, frozenset(resolves)

    def _cleanup_temporaries(self) -> None:
        for path in self.config.directory.glob("*" + _TEMP_SUFFIX):
            path.unlink(missing_ok=True)

    def release(self, path: Path) -> None:
        """Delete one recovered record."""
        path.unlink(missing_ok=True)

    # -- draining ----------------------------------------------------------

    def drain(self, transport: Transport, *, timeout: float = 5.0,
              max_batch: int = 100, project_id: str | None = None,
              timeout_per_mib: float = REQUEST_TIMEOUT_PER_MIB) -> int:
        """Re-send recovered records and return how many were accepted.

        ``project_id`` scopes the upload; the Anvil server rejects event
        batches without it. It must be a canonical UUIDv7, checked before any
        request (``ValueError`` otherwise), because the server answers 400 to
        a malformed one whatever the batch holds.

        Each batch request waits ``max(timeout, timeout_per_mib * body MiB)``,
        the exporter's rule (:meth:`ExporterConfig.timeout_for`): the server
        takes longer to ingest a larger batch, and ``timeout`` stays the floor.
        ``timeout_per_mib=0`` gives every request a flat ``timeout``; a
        negative or non-finite rate raises ``ValueError`` before any request.

        Records are grouped per run and stream, because the server refuses a
        batch whose events carry more than one ``stream_id``: a new batch
        starts whenever ``(run_id, stream_id)`` changes, and records are sent
        in the order they were spooled. Each batch is sent with an
        idempotency key and its records deleted only after the server
        acknowledges them, so a crash mid-drain re-sends rather than loses.
        A gap marker whose record names the events it counts is resolved
        instead of sent when the server has acknowledged all of them in this
        drain: it is deleted, counted in ``status.resolved``, and the stream's
        later records move down one sequence to close its place.
        When ``project_id`` is given, a batch the server rejects for its
        content (400, 409 or 422) is deleted, counted in ``status.rejected``
        and skipped, so one bad run or stream cannot block the others. Any
        other failure, including 404 and every failure of a drain without
        ``project_id`` (which the server answers with 400 whatever the
        records hold), stops the drain and leaves every unconfirmed
        record in place; the caller can retry later.
        """
        if max_batch < 1:
            raise ValueError("max_batch must be positive")
        if not math.isfinite(timeout_per_mib) or timeout_per_mib < 0:
            raise ValueError("timeout_per_mib must be finite and nonnegative")
        if project_id is not None:
            check_uuid7(project_id)
        batch: list[tuple[Path, bytes]] = []
        prefix, suffix = b'{"events":[', b"]}"
        envelope_bytes = len(prefix) + len(suffix)
        batch_bytes = envelope_bytes
        run_id: str | None = None
        stream: tuple[object, object] | None = None
        accepted = 0
        # Events the server acknowledged in this drain.
        delivered: set[object] = set()

        def flush() -> bool:
            nonlocal accepted, batch_bytes
            if not batch:
                return True
            body = prefix + b",".join(wire for _, wire, _ in batch) + suffix
            rejected = False
            try:
                response = transport.post(batch_path(run_id, project_id), body, uuid7(),
                                          scaled_timeout(timeout, timeout_per_mib, len(body)))
                acknowledged(response, len(batch))
            except CaptureRejected:
                if project_id is None:
                    return False  # The answer may be about the missing project_id.
                rejected = True
            except CaptureError:
                return False
            if rejected:
                # The server holds none of these events, so no marker of
                # their stream may be resolved, in this drain or a later one.
                if not self._revoke(stream=stream):
                    return False
                revoked.add(stream)
                for path in [path for path, key in keys.items() if key == stream]:
                    resolves.pop(path, None)
            for path, _, _ in batch:
                self.release(path)
            if rejected:
                self._rejected += len(batch)
            else:
                accepted += len(batch)
                self._drained += len(batch)
                delivered.update(event_id for _, _, event_id in batch)
            batch.clear()
            batch_bytes = envelope_bytes
            return True

        recovered = list(self._recovered())
        resolves = {path: ids for path, _, ids in recovered if ids}
        keys = {path: (event.get("run_id"), event.get("stream_id")) for path, event, _ in recovered}
        revoked: set[tuple[object, object] | None] = set()
        records = self._renumber([(path, event) for path, event, _ in recovered], resolves)
        if records is None:
            return 0
        position = 0
        while position < len(records):
            path, event = records[position]
            position += 1
            key = (event.get("run_id"), event.get("stream_id"))
            covered = resolves.get(path)
            if covered and key not in revoked and _resolvable(event, covered):
                # Learn the fate of the events it counts before deciding.
                if not flush():
                    return accepted
                if covered <= delivered:
                    # Later records move down first: a crash before the
                    # release leaves the gap in place, to be sent next time.
                    rest = self._renumber(records[position:], resolves, {key: event["sequence"]})
                    if rest is None:
                        return accepted
                    records[position:] = rest
                    self.release(path)
                    self._resolved += 1
                    continue
            wire = json.dumps(event, ensure_ascii=True, separators=(",", ":")).encode()
            if batch and (key != stream or len(batch) >= max_batch
                          or batch_bytes + 1 + len(wire) > _MAX_BATCH_BYTES):
                if not flush():
                    return accepted
            stream = key
            run_id = event.get("run_id")
            batch_bytes += len(wire) + int(bool(batch))
            batch.append((path, wire, event.get("event_id")))
        flush()
        return accepted

    def _renumber(self, records: list[tuple[Path, dict]], resolves: dict[Path, frozenset[str]],
                  start: dict[tuple[object, object], int] | None = None,
                  ) -> list[tuple[Path, dict]] | None:
        """Make each stream's spooled sequences contiguous, on disk, before sending.

        The server stores a stream's events only at consecutive sequences. A
        spooled event carries the sequence the server refused it at, so after
        an outage several records share one number, and an exporter's gap
        markers leave holes. Each stream's records are numbered on from the
        lowest one, in the order they were spooled. The new numbers are
        written back before anything is sent, so a drain that fails or
        crashes re-sends byte-identical events, which the server
        deduplicates. ``None`` means a record could not be rewritten.
        ``start`` gives the first number of a stream instead of its lowest one.
        """
        start = start or {}
        following = dict(start)
        for _, event in records:
            key, sequence = (event.get("run_id"), event.get("stream_id")), event.get("sequence")
            if type(sequence) is int and key not in start:
                following[key] = min(following.get(key, sequence), sequence)
        renumbered: list[tuple[Path, dict]] = []
        for path, event in records:
            key = (event.get("run_id"), event.get("stream_id"))
            if type(event.get("sequence")) is int:
                if event["sequence"] != following[key]:
                    payload = event.get("payload")
                    moved = {**event, "sequence": following[key]}
                    if (event.get("type") == "capture.gap" and isinstance(payload, dict)
                            and payload.get("after_sequence") == event["sequence"] - 1):
                        # The exporter's markers follow the event they report
                        # a loss after; keep them pointing at it.
                        moved["payload"] = {**payload, "after_sequence": following[key] - 1}
                    event = moved
                    if not self._rewrite(path, event, resolves.get(path, frozenset())):
                        return None
                following[key] += 1
            renumbered.append((path, event))
        return renumbered

    # -- reporting ---------------------------------------------------------

    @property
    def status(self) -> SpoolStatus:
        records, held = self._usage()
        return SpoolStatus(records=records, bytes=held, refused=self._refused,
                           corrupt=self._corrupt, expired=self._expired,
                           drained=self._drained, rejected=self._rejected,
                           resolved=self._resolved)
