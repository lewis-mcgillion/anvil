"""Local recorder mode: seal each session to ``ANVIL_RECORDER_DIR``, without a server.

The uploader captures a session through the Anvil SDK exactly as it does for
a server, with the same plan and the same redaction policy, but hands the
SDK ``LocalStore`` as its transport. ``LocalStore`` does what the server's
capture routes do with each request: it renders every event as the server's
model does, applies the server's mandatory capture policy, keeps the events in
order, and seals the run with the server's own sealing code
(``anvil_schema.recording``). The result is the run's ``.anvil`` recording
archive, the format ``GET .../recordings/{id}/archive`` returns, so the
existing verification, export and import tooling reads it unchanged.

Nothing here opens a socket. Each run is one file, ``<run_id>.anvil``,
written to a temporary file in the same folder and linked into place (or,
without hard links, renamed over an exclusively created placeholder), so a
reader never sees half a run and an existing run is never replaced. The
folder is ``0o700`` and the file ``0o600``. A run is held to the server's
per-run storage limit and to what one recording archive can hold: past
either, the rest of the session is refused, and the run seals incomplete.

``flagged_runs`` lists the local runs that hold ``/anvil-flag`` checkpoints;
``python -m anvil_claude_code.local flagged DIR`` prints them.
"""

from __future__ import annotations

import errno
import json
import os
import re
import sys
import tempfile
import threading
import zipfile
from pathlib import Path
from typing import Any, Mapping

from .hooks import RECORDER_DIR, private_dir

#: The project a local run is sealed under when ``ANVIL_PROJECT_ID`` is not set.
#: A recording names its project inside its sealed manifest, and import accepts
#: it only into that project, so set ``ANVIL_PROJECT_ID`` to the project you
#: may import into later.
LOCAL_PROJECT_ID = "00000000-0000-7000-8000-000000000000"
SUFFIX = ".anvil"
#: The server's ingest limits (``anvil_server.events``).
MAX_BATCH_EVENTS = 500
MAX_EVENT_BYTES = 256 * 1024
#: The server's per-run storage limit: the bytes of every stored payload,
#: measured as ``accept_batch`` measures them. A batch that would pass it is
#: refused with 413, as the server refuses it, so the run seals incomplete.
MAX_RUN_BYTES = 64 * 1024 * 1024
#: The server's default capture limit on bytes held by a project's unsealed
#: runs (``anvil_server.quota.CaptureLimits``). Here the only unsealed run is
#: the one being captured, and this is larger than ``MAX_RUN_BYTES``, so it
#: never binds and is not checked. The server's other capture limit, concurrent
#: batches per project, is a throttle the SDK retries, with nothing to count here.
MAX_OPEN_BYTES = 1024 * 1024 * 1024
#: The most event data a local run can hold: a recording archive's
#: ``recording.json`` may be at most ``MAX_BUNDLE - MAX_ARTIFACT`` bytes, less
#: room for its manifest and digests. A server run past this seals, but its
#: archive cannot be exported; a local run is its archive, so batches past it
#: are refused as the run limit refuses them, and the run seals incomplete.
RECORDING_ROOM = 1024 * 1024
MAX_RECORDING_BYTES = 56 * 1024 * 1024 - RECORDING_ROOM
FLAG_LABEL = "claude_code.flag"
_RUNS = re.compile(r"/projects/([0-9a-f-]{36})/runs")
_BATCH = re.compile(r"/runs/([0-9a-f-]{36})/events:batch\?project_id=([0-9a-f-]{36})")


class SealRefused(Exception):
    """The run cannot be sealed as it stands (``IncompleteCapture`` on the server)."""


def _response(status: int, body: Mapping[str, Any]):
    from anvil import Response

    return Response(status, {"content-type": "application/json"}, json.dumps(body).encode())


def _charged(document: Mapping[str, Any]) -> int:
    """The bytes the server charges an event against the run's storage limit."""
    return len(json.dumps(document["payload"], separators=(",", ":")).encode())


def _archived(document: Mapping[str, Any]) -> int:
    """The bytes an event adds to its recording archive's ``recording.json``."""
    from anvil_schema.recording import stored_document

    return len(json.dumps(stored_document(document), sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False).encode()) + 1


class LocalStore:
    """An SDK transport that does, in memory, what the server's capture routes do.

    It accepts run creation and event batches for one project, as
    ``POST /projects/{id}/runs`` and ``POST /runs/{id}/events:batch`` do,
    and ``seal`` builds the run's recording archive as the seal job and the
    archive export do.
    """

    def __init__(self, project_id: str) -> None:
        self.project_id = project_id
        self.runs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def post(self, path: str, body: bytes, idempotency_key: str, timeout: float):
        with self._lock:
            match = _RUNS.fullmatch(path)
            if match is not None:
                return self._create(match.group(1))
            match = _BATCH.fullmatch(path)
            if match is not None and match.group(2) == self.project_id:
                return self._ingest(match.group(1), body)
            return _response(404, {"code": "not_found"})

    def _create(self, project_id: str):
        from anvil._types import uuid7

        if project_id != self.project_id:
            return _response(404, {"code": "not_found"})
        run_id, stream_id = uuid7(), uuid7()
        self.runs[run_id] = {"stream_id": stream_id, "events": [], "hashes": {}, "bytes": 0,
                             "recording": 0}
        return _response(201, {"id": run_id, "stream_id": stream_id, "capture_status": "open"})

    def _ingest(self, run_id: str, body: bytes):
        from anvil_schema.recording import content_hash, enforce_event, event_document

        run = self.runs.get(run_id)
        if run is None:
            return _response(404, {"code": "not_found"})
        try:
            batch = json.loads(body)["events"]
            if not isinstance(batch, list) or not 0 < len(batch) <= MAX_BATCH_EVENTS:
                raise ValueError("Invalid batch size")
            documents = [enforce_event(event_document(item)) for item in batch]
        except (ValueError, KeyError, TypeError, RecursionError):
            return _response(400, {"code": "invalid_request"})
        for document in documents:
            if document["run_id"] != run_id or document["stream_id"] != run["stream_id"]:
                return _response(409, {"code": "conflict"})
            size = len(json.dumps(document, separators=(",", ":"), ensure_ascii=False).encode())
            if size > MAX_EVENT_BYTES:
                return _response(413, {"code": "payload_too_large"})
        accepted = duplicates = 0
        fresh = []
        for document in documents:
            digest = content_hash(document)
            known = run["hashes"].get(document["event_id"])
            if known is not None:
                if known != digest:
                    return _response(409, {"code": "conflict"})
                duplicates += 1
            elif any(document["event_id"] == item["event_id"] for item, _ in fresh):
                return _response(409, {"code": "conflict"})
            else:
                fresh.append((document, digest))
        expected = len(run["events"])
        for offset, (document, _) in enumerate(fresh):
            if document["sequence"] != expected + offset:
                return _response(409, {"code": "conflict"})
        # Limits, as accept_batch applies them: the whole batch or none of it.
        charged = sum(_charged(document) for document, _ in fresh)
        archived = sum(_archived(document) for document, _ in fresh)
        if (run["bytes"] + charged > MAX_RUN_BYTES
                or run["recording"] + archived > MAX_RECORDING_BYTES):
            return _response(413, {"code": "payload_too_large"})
        run["bytes"] += charged
        run["recording"] += archived
        for document, digest in fresh:
            run["events"].append(document)
            run["hashes"][document["event_id"]] = digest
            accepted += 1
        return _response(200, {"accepted": accepted, "duplicates": duplicates})

    def seal(self, run_id: str, acknowledge_incomplete: bool) -> tuple[dict, bytes]:
        """The run's manifest and recording archive, as the server would seal and export it."""
        from anvil._types import uuid7
        from anvil_schema.recording import (event_document, recording_archive, seal_recording,
                                            sealed_summary, stored_document)
        from anvil_schema.sealing import IncompleteCapture

        run = self.runs[run_id]
        stored = [stored_document(document) for document in run["events"]]
        # The seal reads stored events back, as the server reads its rows.
        summary = sealed_summary([event_document(event) for event in stored], "2")
        try:
            manifest = seal_recording(run_id, self.project_id, summary, [run["stream_id"]],
                                      acknowledge_incomplete)
        except IncompleteCapture as refused:
            raise SealRefused(str(refused)) from None
        return manifest, recording_archive(uuid7(), run_id, manifest, stored)


def recorder_dir(env: Mapping[str, str]) -> Path | None:
    """The configured local recorder folder, or None when local mode is off.

    Raises ``ValueError`` for a path that is not absolute: the uploader runs
    detached, in whatever directory Claude Code was started from.
    """
    value = env.get(RECORDER_DIR)
    if not value:
        return None
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("recorder directory is not an absolute path")
    return path


def project_id(env: Mapping[str, str]) -> str:
    """The project a local run is sealed under: ``ANVIL_PROJECT_ID``, or ``LOCAL_PROJECT_ID``."""
    from anvil._types import check_uuid7

    return check_uuid7(env.get("ANVIL_PROJECT_ID") or LOCAL_PROJECT_ID)


#: What ``link`` fails with on a filesystem without hard links (FAT, exFAT, some
#: SMB and FUSE mounts), rather than because the name exists.
NO_HARD_LINKS = frozenset({errno.EPERM, errno.EOPNOTSUPP, errno.ENOTSUP, errno.EXDEV, errno.ENOSYS})


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(descriptor, view):]
    os.fsync(descriptor)


def write_run(directory: Path, run_id: str, data: bytes) -> Path:
    """Write one run as ``<run_id>.anvil``, atomically, never over an existing file.

    The bytes go to a ``0o600`` temporary file in the same folder and are
    flushed to disk. Then, where the filesystem has hard links, the temporary
    file is linked to the run's name: the link fails if that name exists, and
    the run appears whole or not at all, even across a crash.

    Where it has none (``link`` fails with one of ``NO_HARD_LINKS``), the run's
    name is first created empty with ``O_CREAT | O_EXCL``, which fails if it
    exists, and the temporary file is then renamed over that placeholder. A
    reader still never sees part of a run and an existing run is never
    replaced, but the name exists, empty, from the moment it is claimed until
    the rename; a crash in between leaves that empty file, which is not a
    readable run. On any error the placeholder is removed.

    The temporary name is removed whatever happens, so a full disk leaves nothing.
    """
    from anvil._types import check_uuid7

    check_uuid7(run_id)
    directory = private_dir(directory)
    final = directory / f"{run_id}{SUFFIX}"
    descriptor, temporary = tempfile.mkstemp(prefix=f".{run_id}.", suffix=".tmp", dir=directory)
    try:
        try:
            _write_all(descriptor, data)
        finally:
            os.close(descriptor)
        try:
            os.link(temporary, final)
        except OSError as error:
            if error.errno not in NO_HARD_LINKS:
                raise
            _claim_and_rename(temporary, final)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass  # Renamed into place.
    try:
        folder = os.open(directory, os.O_RDONLY)
    except OSError:
        return final
    try:
        os.fsync(folder)
    except OSError:
        pass
    finally:
        os.close(folder)
    return final


def _claim_and_rename(temporary: str, final: Path) -> None:
    """Without hard links: claim ``final`` exclusively, then rename the complete file over it."""
    placeholder = os.open(final, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    os.close(placeholder)
    try:
        os.replace(temporary, final)
    except BaseException:
        os.unlink(final)
        raise


def read_recording(path: Path) -> dict[str, Any]:
    """The ``recording.json`` document of a local run, unverified.

    For listing your own runs. To check one, use the server's verification
    (``anvil_server.bundles.verify_importable_recording``).
    """
    from anvil_schema.recording import MAX_BUNDLE

    if path.stat().st_size > MAX_BUNDLE:
        raise ValueError("run is larger than a recording archive can be")
    with zipfile.ZipFile(path) as archive:
        info = archive.getinfo("recording.json")
        if info.file_size > MAX_BUNDLE:
            raise ValueError("recording is too large")
        with archive.open(info) as member:
            document = json.loads(member.read(MAX_BUNDLE + 1))
    if not isinstance(document, dict) or not isinstance(document.get("events"), list):
        raise ValueError("not a recording")
    return document


def flagged_runs(directory: Path) -> list[dict[str, Any]]:
    """Local runs holding at least one ``claude_code.flag`` checkpoint, oldest run first.

    Each is ``{"run_id", "path", "session_id", "flags"}``, ``flags`` being
    the checkpoints' states in order (reason, time, and what they follow).
    Files that are not readable runs are skipped.
    """
    listed = []
    for path in sorted(directory.glob(f"*{SUFFIX}")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            recording = read_recording(path)
        except (OSError, ValueError, KeyError, zipfile.BadZipFile):
            continue
        events = [e for e in recording["events"] if isinstance(e, dict)
                  and isinstance(e.get("payload"), dict)]
        flags = [e["payload"].get("state") for e in events if e.get("type") == "state.checkpoint"
                 and e["payload"].get("label") == FLAG_LABEL]
        if not flags:
            continue
        started = next((e["payload"] for e in events if e.get("type") == "run.started"), {})
        session = started.get("input", {}).get("session_id") if isinstance(started.get("input"), dict) else None
        listed.append({"run_id": recording.get("run_id"), "path": str(path), "session_id": session,
                       "flags": flags})
    return listed


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] != "flagged":
        sys.stderr.write("usage: python -m anvil_claude_code.local flagged DIR\n")
        return 2
    for run in flagged_runs(Path(argv[2])):
        sys.stdout.write(json.dumps(run, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
