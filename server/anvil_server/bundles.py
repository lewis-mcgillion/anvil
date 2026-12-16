"""Bounded portable recording bundles, without filesystem extraction."""

import hashlib
import io
import json
import re
import struct
import zipfile
from uuid import UUID

from pydantic import ValidationError

from .events import Event, event_hash
from .policy import enforce
from .sealing import seal

MAX_ARTIFACT = 8 * 1024 * 1024
MAX_BUNDLE = 64 * 1024 * 1024
MAX_FILES = 1024
REPRODUCIBLE_ZIP_TIME = (1980, 1, 1, 0, 0, 0)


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


def import_bundle(data: bytes) -> tuple[dict, dict[str, bytes]]:
    if len(data) > MAX_BUNDLE:
        raise ValueError("Bundle too large")
    try:
        return _read_bundle(data)
    except (zipfile.BadZipFile, zipfile.LargeZipFile, EOFError, UnicodeDecodeError, KeyError, TypeError, OverflowError) as error:
        raise ValueError("Invalid archive") from error


# A central-directory record is 46 bytes plus its name, extra field and
# comment; a member name is at most `artifacts/` and a 64-digit hash, so 256
# bytes a member leaves room for an extra field without admitting thousands
# of undeclared records.
_MAX_DIRECTORY = MAX_FILES * 256
_END_OF_DIRECTORY = b"PK\x05\x06"
_ZIP64_LOCATOR = b"PK\x06\x07"


def _check_directory_bounds(data: bytes):
    """Refuse an oversized central directory before zipfile parses it.

    zipfile reads every central-directory record into memory when an
    archive is opened, so a directory declaring a million members costs
    seconds and hundreds of MiB before any member limit can be applied.
    Bundles never need ZIP64, so its records are refused outright.
    """
    end = data.rfind(_END_OF_DIRECTORY)
    if end < 0 or len(data) - end < 22:
        raise ValueError("Invalid archive")
    if end >= 20 and data[end - 20:end - 16] == _ZIP64_LOCATOR:
        raise ValueError("ZIP64 archives are not supported")
    _, _, _, entries, size, _, _ = struct.unpack("<4H2LH", data[end + 4:end + 22])
    if entries > MAX_FILES or size > _MAX_DIRECTORY:
        raise ValueError("Archive directory too large")


def _read_bundle(data: bytes) -> tuple[dict, dict[str, bytes]]:
    _check_directory_bounds(data)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        files = archive.infolist()
        names = [info.filename for info in files]
        if len(files) > MAX_FILES or len(names) != len(set(names)) or "manifest.json" not in names:
            raise ValueError("Invalid archive members")
        if any(info.is_dir() or info.flag_bits & 1 or info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
               or (info.file_size > MAX_ARTIFACT and info.filename != "recording.json")
               or info.external_attr >> 16 & 0o170000 == 0o120000
               or info.filename not in {"manifest.json", "recording.json"}
               and not re.fullmatch(r"artifacts/[0-9a-f]{64}", info.filename) for info in files):
            raise ValueError("Unsafe archive member")
        if sum(info.file_size for info in files) > MAX_BUNDLE:
            raise ValueError("Decompression limit exceeded")
        manifest_info = archive.getinfo("manifest.json")
        if manifest_info.file_size > MAX_ARTIFACT:
            raise ValueError("Manifest too large")
        with archive.open("manifest.json") as member:
            manifest = json.loads(member.read(MAX_ARTIFACT + 1))
        if (not isinstance(manifest, dict) or
                set(manifest) - {"schema_version", "recording_id", "artifacts", "recording_sha256", "recording_size"} or
                manifest.get("schema_version") != "1" or not manifest.get("recording_id") or
                not isinstance(manifest.get("artifacts"), list)):
            raise ValueError("Invalid manifest")
        artifacts = {}
        expected = {"manifest.json"}
        if "recording_sha256" in manifest:
            if ("recording.json" not in names or type(manifest.get("recording_size")) is not int
                    or manifest["recording_size"] < 0 or manifest["recording_size"] > MAX_BUNDLE):
                raise ValueError("Missing recording data")
            with archive.open("recording.json") as member:
                contents = member.read(MAX_BUNDLE + 1)
            if (len(contents) != manifest["recording_size"] or
                    hashlib.sha256(contents).hexdigest() != manifest["recording_sha256"]):
                raise ValueError("Recording integrity failure")
            try:
                recording = json.loads(contents)
            except (ValueError, UnicodeDecodeError) as error:
                raise ValueError("Invalid recording data") from error
            if not isinstance(recording, dict) or recording.get("schema_version") != "1":
                raise ValueError("Invalid recording schema")
            manifest["recording"] = recording
            expected.add("recording.json")
        elif "recording.json" in names:
            raise ValueError("Unmanifested recording")
        for entry in manifest["artifacts"]:
            if not isinstance(entry, dict) or set(entry) != {"name", "sha256", "size", "media_type"}:
                raise ValueError("Invalid artifact entry")
            name, digest, size = entry["name"], entry["sha256"], entry["size"]
            if (not isinstance(name, str) or not isinstance(digest, str)
                    or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                    or type(size) is not int or size < 0
                    or not isinstance(entry["media_type"], str)):
                raise ValueError("Invalid artifact metadata")
            validate_artifact_name(name)
            path = "artifacts/" + digest
            if path in expected or name in artifacts or path not in names or size > MAX_ARTIFACT:
                raise ValueError("Invalid artifact mapping")
            expected.add(path)
            with archive.open(path) as artifact:
                contents = artifact.read(MAX_ARTIFACT + 1)
            if len(contents) != size or hashlib.sha256(contents).hexdigest() != digest:
                raise ValueError("Artifact integrity failure")
            artifacts[name] = contents
        if set(names) != expected:
            raise ValueError("Unexpected archive members")
        return manifest, artifacts


def sealed_summary(events: list[Event], schema_version: str | None) -> list[dict]:
    """Per-event evidence attested by a manifest's payload_sha256.

    Schema version 1 attests event metadata only. Version 2 also attests each
    event's canonical content hash, so payload edits change the digest.
    """
    return [{"event_id": str(event.event_id), "stream_id": str(event.stream_id),
             "sequence": event.sequence, "type": event.type,
             "parent_event_ids": [str(parent) for parent in event.parent_event_ids],
             "invocation_id": str(event.invocation_id) if event.invocation_id else None,
             "replay_safe": event.replay_safe,
             **({"content_hash": event_hash(event).hex()} if schema_version == "2" else {})}
            for event in events]


def validate_recording_archive(data: bytes) -> tuple[dict, list[Event], dict[str, bytes]]:
    manifest, artifacts = import_bundle(data)
    recording = manifest.get("recording")
    if not isinstance(recording, dict) or not isinstance(recording.get("manifest"), dict):
        raise ValueError("Recording content missing")
    try:
        recording_id = UUID(manifest["recording_id"])
        run_id = UUID(recording["run_id"])
        project_id = UUID(recording["manifest"]["project_id"])
        if not isinstance(recording["events"], list):
            raise ValueError("Events must be a list")
        events = [Event.model_validate(item) for item in recording["events"]]
    except (KeyError, TypeError, ValueError, ValidationError) as error:
        raise ValueError("Invalid recording contents") from error
    if (recording_id.version != 7 or run_id.version != 7 or project_id.version != 7 or
            any(event.run_id != run_id for event in events)):
        raise ValueError("Invalid recording identities")
    if recording["manifest"].get("run_id") != str(run_id):
        raise ValueError("Recording run mismatch")
    if recording["manifest"].get("project_id") != str(project_id):
        raise ValueError("Recording project mismatch")
    digest = hashlib.sha256(json.dumps(recording["manifest"], sort_keys=True,
                                       separators=(",", ":")).encode()).hexdigest()
    if digest != recording.get("manifest_sha256"):
        raise ValueError("Recording manifest integrity failure")
    if recording["manifest"].get("event_count") != len(events):
        raise ValueError("Event count mismatch")
    if len({event.event_id for event in events}) != len(events):
        raise ValueError("Duplicate event identities")
    positions = [(event.stream_id, event.sequence) for event in events]
    if len(set(positions)) != len(positions):
        raise ValueError("Duplicate event positions")
    encoded_events = json.dumps(recording["events"], sort_keys=True, separators=(",", ":"),
                                ensure_ascii=False).encode()
    if hashlib.sha256(encoded_events).hexdigest() != recording.get("events_sha256"):
        raise ValueError("Recording event integrity failure")
    streams = sorted({str(event.stream_id) for event in events})
    stream_details = [{"stream_id": stream_id,
                       "terminal": any(str(event.stream_id) == stream_id and
                                       event.type in {"run.completed", "run.failed"} for event in events)}
                      for stream_id in streams]
    version = recording["manifest"].get("schema_version")
    checked = seal(str(run_id), str(project_id), sealed_summary(events, version), stream_details,
                   [], True, schema_version=version)
    if any(recording["manifest"].get(field) != checked[field] for field in (
            "capture_completeness", "execution_outcome", "replay_eligibility", "payload_sha256",
            "stream_count", "event_count")):
        raise ValueError("Recording evidence does not match manifest")
    if (recording["manifest"].get("capture_completeness") not in
            {"sealed_complete", "sealed_incomplete"}):
        raise ValueError("Invalid recording state")
    listed_artifacts = recording["manifest"].get("artifacts", [])
    if (not isinstance(listed_artifacts, list) or len(listed_artifacts) != len(artifacts) or
            {entry.get("name"): entry.get("sha256") for entry in listed_artifacts if isinstance(entry, dict)} !=
            {name: hashlib.sha256(content).hexdigest() for name, content in artifacts.items()}):
        raise ValueError("Recording artifact evidence mismatch")
    return recording, events, artifacts


class RecordingPolicyError(ValueError):
    """A verified archive holds a payload the server's redaction policy would change."""


def verify_importable_recording(data: bytes) -> tuple[dict, list[Event], dict[str, bytes]]:
    """Verify a recording archive exactly as ``POST /imports:verified`` does.

    Beyond :func:`validate_recording_archive`, every event payload must pass
    the server's redaction policy unchanged: ingest would have redacted such a
    value (and sealed the recording ineligible), so an archive that still holds
    one was not sealed by this policy and is refused. The error never carries
    the payload.
    """
    recording, events, artifacts = validate_recording_archive(data)
    if any(redacted for _, redacted in (enforce(event.type, event.payload) for event in events)):
        raise RecordingPolicyError("Recording holds values the redaction policy refuses")
    return recording, events, artifacts
