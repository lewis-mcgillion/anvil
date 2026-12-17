"""Seal a captured run and write its recording archive, exactly as the server does.

The server stores events after its mandatory capture policy, hashes each one,
seals the run over a per-event summary and exports it as a ``.anvil`` archive.
A recorder that has no server (the Claude Code plugin's local mode) must
produce the same recording from the same events, so these steps live here,
in the package both can import, and the server uses them:

* ``require_storable`` and ``enforced``: the checks and the policy step every
  write path applies before an event is stored (``anvil_server.events``);
* ``content_hash`` and ``sealed_summary``: what a manifest attests per event
  (``anvil_server.events.event_hash``, ``anvil_server.bundles.sealed_summary``);
* ``seal_recording`` and ``manifest_sha256``: the manifest and its digest
  (``anvil_server.capture.seal_run``), over ``anvil_schema.sealing.seal``;
* ``export_bundle`` and ``recording_archive``: the archive format
  (``anvil_server.bundles``, ``anvil_server.exports``).

The server parses events with its own model. ``event_document`` and
``stored_document`` render a wire event the way that model and the event
store render it, for a recorder without either; the server's tests pin that
both renderings are the server's.

Pure and in-memory: there is nothing to cancel and no resource to clean up.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import re
import zipfile
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping
from uuid import UUID

from .capture_policy import enforce
from .sealing import seal

__all__ = [
    "MAX_ARTIFACT", "MAX_BUNDLE", "MAX_FILES", "REPRODUCIBLE_ZIP_TIME", "TERMINAL_TYPES",
    "content_hash", "enforce_event", "enforced", "event_document", "export_bundle",
    "jsonb_value", "manifest_sha256", "recording_archive", "require_storable", "seal_recording",
    "sealed_summary", "stored_document", "validate_artifact_name",
]

MAX_ARTIFACT = 8 * 1024 * 1024
MAX_BUNDLE = 64 * 1024 * 1024
MAX_FILES = 1024
REPRODUCIBLE_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
TERMINAL_TYPES = frozenset({"run.completed", "run.failed"})

_TYPE = re.compile(r"(run\.(started|completed|failed)|message\.created|model\.(requested|chunk|completed|failed)"
                   r"|tool\.(requested|completed|failed)|state\.checkpoint|capture\.gap|fault\.applied)")
_TRACE = re.compile(r"[0-9a-f]{32}")
_SPAN = re.compile(r"[0-9a-f]{16}")
_REQUIRED = ("schema_version", "event_id", "run_id", "stream_id", "sequence", "type", "occurred_at",
             "payload")
_FIELDS = frozenset({*_REQUIRED, "trace_id", "span_id", "parent_event_ids", "invocation_id",
                     "replay_safe"})


def require_storable(value: object) -> None:
    """Reject what PostgreSQL text and jsonb can never store.

    A NUL character in any string or key, or a non-finite number, would fail
    the insert; refusing it here makes it a 400 the client will not retry.
    Iterative, so deeply nested input cannot exhaust the recursion limit.
    """
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if "\x00" in item:
                raise ValueError("NUL characters cannot be stored")
        elif isinstance(item, float):
            if not math.isfinite(item):
                raise ValueError("Non-finite numbers cannot be stored")
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend(item)


def enforced(event_type: str, payload: dict, replay_safe: bool) -> tuple[dict, bool]:
    """An event's payload after the mandatory capture policy, and its replay safety.

    The schema and the SDK put the flag in the payload. The legacy top-level
    field (``replay_safe``) only counts when the payload does not carry one.
    The two are combined, never granted: replaying a redacted placeholder
    would fabricate evidence of an exchange that never happened.
    """
    scrubbed, redacted = enforce(event_type, payload)
    declared = payload.get("replay_safe")
    declared_safe = declared is True if declared is not None else replay_safe
    return scrubbed, bool(declared_safe and not redacted)


def content_hash(document: Mapping[str, Any]) -> bytes:
    """The SHA-256 of an event's canonical content: sorted keys, compact, UTF-8.

    ``document`` is the event as the server's model renders it in JSON mode,
    without null fields (``event_document``).
    """
    return hashlib.sha256(json.dumps(document, separators=(",", ":"), sort_keys=True,
                                     ensure_ascii=False).encode()).digest()


def _uuid7(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("Expected UUIDv7")
    parsed = UUID(value)
    if parsed.version != 7:
        raise ValueError("Expected UUIDv7")
    return str(parsed)


def _moment(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Expected an RFC 3339 time")
    text = value[:-1] + "+00:00" if value[-1:] in ("Z", "z") else value
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("Expected a time with a UTC offset")
    return moment


def _render(moment: datetime) -> str:
    text = moment.isoformat()
    return text[:-6] + "Z" if text.endswith("+00:00") else text


def event_document(event: Mapping[str, Any]) -> dict[str, Any]:
    """A v1 event as the server's ``Event`` model renders it: JSON mode, no null fields.

    Refuses what the model refuses (unknown fields, identifiers that are not
    UUIDv7, a negative sequence, an unknown type, a payload PostgreSQL cannot
    store) and, stricter than the model, a time without a UTC offset.
    """
    if not isinstance(event, Mapping) or set(event) - _FIELDS or any(f not in event for f in _REQUIRED):
        raise ValueError("Invalid event fields")
    if event["schema_version"] != "1":
        raise ValueError("Unsupported event schema version")
    sequence = event["sequence"]
    if type(sequence) is not int or sequence < 0:
        raise ValueError("Invalid sequence")
    if not isinstance(event["type"], str) or _TYPE.fullmatch(event["type"]) is None:
        raise ValueError("Invalid event type")
    payload = event["payload"]
    if not isinstance(payload, dict):
        raise ValueError("Payload must be an object")
    require_storable(payload)
    replay_safe = event.get("replay_safe", False)
    if type(replay_safe) is not bool:
        raise ValueError("replay_safe must be a boolean")
    parents = event.get("parent_event_ids", [])
    if not isinstance(parents, list):
        raise ValueError("parent_event_ids must be a list")
    document: dict[str, Any] = {
        "schema_version": "1", "event_id": _uuid7(event["event_id"]), "run_id": _uuid7(event["run_id"]),
        "stream_id": _uuid7(event["stream_id"]), "sequence": sequence, "type": event["type"],
        "occurred_at": _render(_moment(event["occurred_at"])),
        "parent_event_ids": [_uuid7(parent) for parent in parents], "payload": payload,
        "replay_safe": replay_safe}
    for field, pattern in (("trace_id", _TRACE), ("span_id", _SPAN)):
        value = event.get(field)
        if value is not None:
            if not isinstance(value, str) or pattern.fullmatch(value) is None:
                raise ValueError(f"Invalid {field}")
            document[field] = value
    if event.get("invocation_id") is not None:
        document["invocation_id"] = _uuid7(event["invocation_id"])
    return document


def enforce_event(document: Mapping[str, Any]) -> dict[str, Any]:
    """An ``event_document`` after the mandatory capture policy, as the server stores it."""
    payload, replay_safe = enforced(document["type"], document["payload"], document["replay_safe"])
    return {**document, "payload": payload, "replay_safe": replay_safe}


def _jsonb_number(number: float) -> int | float:
    text = repr(number)  # What json.dumps writes, and PostgreSQL parses.
    if number == 0:
        return 0.0  # numeric has no negative zero: -0.0 is stored, and read, as 0.0.
    mantissa, _, exponent = text.partition("e")
    if not exponent:
        return number
    whole, _, fraction = mantissa.partition(".")
    if len(fraction) > int(exponent):
        # Read back as plain decimal digits (1e-07 as 0.0000001): the same float.
        return number
    # No digits after the point (numeric's display scale is 0): read back as an integer.
    return int(whole + fraction) * 10 ** (int(exponent) - len(fraction))


def jsonb_value(value: Any) -> Any:
    """``value`` as the server reads it back after storing it in a PostgreSQL ``jsonb`` column.

    The server writes a payload with ``json.dumps`` and reads it with
    ``json.loads`` of ``jsonb``'s text form, and its seal and archive hash what
    it read. ``jsonb`` stores each number as ``numeric``, which keeps the
    digits and the count of digits after the point, so only two kinds of
    float change: one whose ``repr`` has an exponent and no digits after the
    point once scaled (``1e+20``, ``1.5e+16``, every float of magnitude 1e16
    or more) comes back as an integer, and ``-0.0`` comes back as ``0.0``.
    Every other value comes back equal and renders the same. Strings, keys,
    booleans, integers and nesting are unchanged; ``jsonb``'s key order does
    not matter because hashes and archives sort keys.
    """
    if isinstance(value, float):
        return _jsonb_number(value)
    if isinstance(value, dict):
        return {key: jsonb_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [jsonb_value(item) for item in value]
    return value


def stored_document(document: Mapping[str, Any]) -> dict[str, Any]:
    """An event as the event store renders a stored row (``anvil_server.events.stored_event``).

    This is the form recording archives hold: every field present, times in
    UTC, and the payload as ``jsonb`` reads it back (``jsonb_value``).
    """
    return {"event_id": document["event_id"], "run_id": document["run_id"],
            "stream_id": document["stream_id"], "sequence": document["sequence"],
            "schema_version": document["schema_version"], "type": document["type"],
            "occurred_at": _moment(document["occurred_at"]).astimezone(timezone.utc).isoformat(),
            "trace_id": document.get("trace_id"), "span_id": document.get("span_id"),
            "parent_event_ids": list(document.get("parent_event_ids", [])),
            "invocation_id": document.get("invocation_id"), "payload": jsonb_value(document["payload"]),
            "replay_safe": document["replay_safe"]}


def sealed_summary(documents: Iterable[Mapping[str, Any]], schema_version: str | None) -> list[dict]:
    """Per-event evidence attested by a manifest's ``payload_sha256``.

    Schema version 1 attests event metadata only. Version 2 also attests each
    event's canonical content hash, so payload edits change the digest.
    ``documents`` are events as ``event_document`` renders them.
    """
    return [{"event_id": document["event_id"], "stream_id": document["stream_id"],
             "sequence": document["sequence"], "type": document["type"],
             "parent_event_ids": list(document.get("parent_event_ids", [])),
             "invocation_id": document.get("invocation_id"),
             "replay_safe": document["replay_safe"],
             **({"content_hash": content_hash(document).hex()} if schema_version == "2" else {})}
            for document in documents]


def seal_recording(run_id: str, project_id: str, summary: list[dict], stream_ids: Iterable[str],
                   acknowledge_incomplete: bool = False,
                   artifacts: Iterable[Mapping[str, Any]] = ()) -> dict:
    """A run's schema version 2 manifest, from its ``sealed_summary`` and streams.

    A stream is terminal when it holds ``run.completed`` or ``run.failed``.
    ``artifacts`` are the run's artifact entries (``id``, ``name``,
    ``content_type``, ``sha256``, ``size_bytes``). Raises
    ``IncompleteCapture`` for an incomplete run that is not acknowledged.
    """
    streams = [{"stream_id": stream_id,
                "terminal": any(event["stream_id"] == stream_id and event["type"] in TERMINAL_TYPES
                                for event in summary)} for stream_id in stream_ids]
    manifest = seal(run_id, project_id, summary, streams, [], acknowledge_incomplete, schema_version="2")
    manifest["artifacts"] = [dict(artifact) for artifact in artifacts]
    return manifest


def manifest_sha256(manifest: Mapping[str, Any]) -> str:
    """The digest a recording stores for its manifest, and import checks."""
    return hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_artifact_name(name: str):
    """Refuse a name that cannot be a bundle member; uploads apply it too."""
    if not name or name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name:
        raise ValueError("Unsafe artifact name")


def _write_reproducible(archive: zipfile.ZipFile, name: str, contents: bytes):
    member = zipfile.ZipInfo(name, date_time=REPRODUCIBLE_ZIP_TIME)
    member.compress_type = zipfile.ZIP_DEFLATED
    member.external_attr = 0o600 << 16
    archive.writestr(member, contents)


def export_bundle(recording_id: str, artifacts: dict[str, bytes],
                  recording: dict | None = None) -> bytes:
    if not recording_id or len(artifacts) + (2 if recording is not None else 1) > MAX_FILES:
        raise ValueError("Invalid bundle metadata")
    entries = []
    hashes = set()
    for name, contents in artifacts.items():
        validate_artifact_name(name)
        if len(contents) > MAX_ARTIFACT:
            raise ValueError("Artifact too large")
        digest = hashlib.sha256(contents).hexdigest()
        if digest in hashes:
            raise ValueError("Duplicate artifact content")
        hashes.add(digest)
        entries.append({"name": name, "sha256": digest, "size": len(contents), "media_type": "application/octet-stream"})
    manifest = {"schema_version": "1", "recording_id": recording_id, "artifacts": entries}
    recording_bytes = None
    if recording is not None:
        recording_bytes = json.dumps(recording, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()
        if len(recording_bytes) > MAX_BUNDLE - MAX_ARTIFACT:
            raise ValueError("Recording too large")
        manifest["recording_sha256"] = hashlib.sha256(recording_bytes).hexdigest()
        manifest["recording_size"] = len(recording_bytes)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        _write_reproducible(archive, "manifest.json", json.dumps(manifest, sort_keys=True).encode())
        if recording_bytes is not None:
            _write_reproducible(archive, "recording.json", recording_bytes)
        for entry in entries:
            _write_reproducible(archive, "artifacts/" + entry["sha256"], artifacts[entry["name"]])
    if output.tell() > MAX_BUNDLE:
        raise ValueError("Bundle too large")
    return output.getvalue()


def recording_archive(recording_id: str, run_id: str, manifest: dict, events: list[dict],
                      artifacts: dict[str, bytes] | None = None,
                      manifest_digest: str | None = None) -> bytes:
    """A recording's ``.anvil`` archive, as ``GET .../recordings/{id}/archive`` returns it.

    ``events`` are the run's stored events (``stored_document``) in stream
    order. ``manifest_digest`` is the stored manifest digest, computed from
    ``manifest`` when not given.
    """
    payload = {"schema_version": "1", "run_id": run_id, "manifest": manifest,
               "manifest_sha256": manifest_digest or manifest_sha256(manifest), "events": events}
    payload["events_sha256"] = hashlib.sha256(json.dumps(
        events, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    return export_bundle(recording_id, artifacts or {}, payload)
