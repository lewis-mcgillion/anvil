import hashlib
import io
import json
import random
import struct
import zipfile
from datetime import datetime, timezone

import pytest
from linear_time import assert_linear_time

from anvil_server.bundles import (MAX_ARTIFACT, MAX_BUNDLE, MAX_FILES, export_bundle, import_bundle,
                                  sealed_summary, validate_recording_archive)
from anvil_server.events import Event
from anvil_server.identifiers import new_uuid7
from anvil_server.sealing import seal


def test_bundle_round_trip():
    manifest, data = import_bundle(export_bundle("recording", {"trace.json": b"safe"}))
    assert data == {"trace.json": b"safe"}
    assert manifest["recording_id"] == "recording"


def test_unsafe_member_and_oversized_data_rejected():
    with pytest.raises(ValueError):
        export_bundle("recording", {"../secret": b"unsafe"})
    with pytest.raises(ValueError):
        export_bundle("recording", {"big": b"x" * (MAX_ARTIFACT + 1)})
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("../unexpected", "unsafe")
    with pytest.raises(ValueError):
        import_bundle(output.getvalue())


def test_recording_round_trip_and_tamper_detection():
    recording = {"schema_version": "1", "run_id": "sample", "events": [{"type": "run.completed"}]}
    archive = export_bundle("recording", {}, recording)
    manifest, artifacts = import_bundle(archive)
    assert artifacts == {}
    assert manifest["recording"] == recording
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(archive)) as original, zipfile.ZipFile(output, "w") as modified:
        for member in original.namelist():
            contents = original.read(member)
            modified.writestr(member, b'{}' if member == "recording.json" else contents)
    with pytest.raises(ValueError, match="integrity"):
        import_bundle(output.getvalue())


RUN, PROJECT, STREAM, EVENT = new_uuid7(), new_uuid7(), new_uuid7(), new_uuid7()


def sealed_run(text, schema_version="2"):
    event = Event(schema_version="1", event_id=EVENT, run_id=RUN, stream_id=STREAM, sequence=0,
                  type="run.completed", occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                  payload={"text": text}, replay_safe=True)
    manifest = seal(str(RUN), str(PROJECT), sealed_summary([event], schema_version),
                    [{"stream_id": str(STREAM), "terminal": True}], [],
                    schema_version=schema_version)
    return manifest, [event.model_dump(mode="json")]


def recording_archive(manifest, events):
    def digest(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                         ensure_ascii=False).encode()).hexdigest()
    return export_bundle(str(new_uuid7()), {}, {
        "schema_version": "1", "run_id": str(RUN), "manifest": manifest, "events": events,
        "manifest_sha256": digest(manifest), "events_sha256": digest(events)})


def test_schema_two_digest_covers_payload_text():
    assert sealed_run("original")[0]["payload_sha256"] != sealed_run("edited")[0]["payload_sha256"]
    assert sealed_run("original", "1")[0]["payload_sha256"] == sealed_run("edited", "1")[0]["payload_sha256"]


def test_schema_two_archive_rejects_payload_tampering():
    manifest, events = sealed_run("original")
    assert manifest["schema_version"] == "2"
    recording, _, _ = validate_recording_archive(recording_archive(manifest, events))
    assert recording["manifest"] == manifest
    tampered = [{**events[0], "payload": {"text": "edited"}}]
    with pytest.raises(ValueError, match="does not match manifest"):
        validate_recording_archive(recording_archive(manifest, tampered))


def test_schema_one_archive_stays_verifiable_and_unknown_versions_fail():
    manifest, events = sealed_run("original", "1")
    assert validate_recording_archive(recording_archive(manifest, events))[0]["manifest"] == manifest
    with pytest.raises(ValueError, match="Unsupported manifest schema version"):
        validate_recording_archive(recording_archive({**manifest, "schema_version": "3"}, events))


def test_legacy_bundle_cannot_be_imported_as_recording():
    with pytest.raises(ValueError, match="Recording content missing"):
        validate_recording_archive(export_bundle("old", {"asset": b"data"}))


def test_unrecognized_manifest_fields_are_rejected():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("manifest.json", json.dumps({"schema_version": "1", "recording_id": "test",
                                                      "artifacts": [], "untrusted": "extra"}))
    with pytest.raises(ValueError, match="Invalid manifest"):
        import_bundle(output.getvalue())


DEEP_JSON = b"[" * 100000 + b"]" * 100000


def deeply_nested_archive(member):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        if member == "manifest.json":
            archive.writestr("manifest.json", DEEP_JSON)
        else:
            archive.writestr("manifest.json", json.dumps({
                "schema_version": "1", "recording_id": "test", "artifacts": [],
                "recording_sha256": hashlib.sha256(DEEP_JSON).hexdigest(), "recording_size": len(DEEP_JSON)}))
            archive.writestr("recording.json", DEEP_JSON)
    return output.getvalue()


@pytest.mark.parametrize("member", ["manifest.json", "recording.json"])
def test_json_nested_too_deeply_to_parse_is_an_invalid_archive(member):
    with pytest.raises(ValueError, match=r"^Invalid archive$"):
        import_bundle(deeply_nested_archive(member))


def archive_of_exactly(size):
    # Random artifacts do not deflate, so eight near-limit ones fill most of a
    # bundle; the archive comment pads it to the exact size.
    rng = random.Random(0)
    archive = export_bundle("recording", {f"artifact-{index}": rng.randbytes(MAX_ARTIFACT - 6000)
                                          for index in range(8)})
    padding = size - len(archive)
    assert archive.endswith(b"\x00\x00") and 0 <= padding <= 0xFFFF
    return archive[:-2] + struct.pack("<H", padding) + b" " * padding


def test_bundle_size_limit_is_inclusive():
    archive = archive_of_exactly(MAX_BUNDLE)
    manifest, artifacts = import_bundle(archive)
    assert len(artifacts) == 8
    assert manifest["recording_id"] == "recording"
    with pytest.raises(ValueError, match=r"^Bundle too large$"):
        import_bundle(archive + b" ")


@pytest.mark.parametrize("invalid", [b"not a zip", b"PK\\x03\\x04"])
def test_malformed_archive_returns_validation_error(invalid):
    with pytest.raises(ValueError):
        import_bundle(invalid)


@pytest.mark.parametrize("size", [-1, True, "1"])
def test_invalid_artifact_size_is_rejected(size):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("manifest.json", json.dumps({"schema_version": "1", "recording_id": "test",
            "artifacts": [{"name": "asset", "sha256": "a" * 64, "size": size,
                           "media_type": "application/octet-stream"}]}))
        archive.writestr("artifacts/" + "a" * 64, b"x")
    with pytest.raises(ValueError):
        import_bundle(output.getvalue())


def test_duplicate_archive_member_is_rejected():
    output = io.BytesIO()
    manifest = json.dumps({"schema_version": "1", "recording_id": "test", "artifacts": []})
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("manifest.json", manifest)
        archive.writestr("manifest.json", manifest)
    with pytest.raises(ValueError, match="Invalid archive members"):
        import_bundle(output.getvalue())


def test_compressed_bomb_is_rejected_before_decompression():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps({"schema_version": "1",
                                                      "recording_id": "test", "artifacts": []}))
        archive.writestr("recording.json", b"a" * (MAX_BUNDLE + 1))
    with pytest.raises(ValueError, match="Decompression limit exceeded"):
        import_bundle(output.getvalue())


def _central_directory_archive(entries: int, declared: int | None = None, zip64: bool = True,
                               name_length: int = 1, longer: int = 0) -> bytes:
    """An archive that is nothing but a central directory of `entries` records.

    Every record is 46 bytes plus a name of `name_length` bytes; `longer`
    extra bytes go on the last name.
    """
    import struct

    def record(length):
        return struct.pack("<4s4B4HL2L5H2L", b"PK\x01\x02", 20, 0, 20, 0, 0, 0, 0, 0,
                           0, 0, 0, length, 0, 0, 0, 0, 0, 0) + b"a" * length

    directory = record(name_length) * (entries - 1) + record(name_length + longer)
    total = entries if declared is None else declared
    if not zip64:
        return directory + struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, total, total,
                                       len(directory), 0, 0)
    end64 = struct.pack("<4sQ2H2L4Q", b"PK\x06\x06", 44, 45, 45, 0, 0, total, total,
                        len(directory), 0)
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, len(directory), 1)
    end = struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, 0xFFFF, 0xFFFF,
                      0xFFFFFFFF, 0xFFFFFFFF, 0)
    return directory + end64 + locator + end


def test_a_central_directory_of_a_million_entries_is_refused_before_parsing():
    import time
    from unittest import mock

    def refuse(archive):
        with pytest.raises(ValueError, match="^ZIP64 archives are not supported$"):
            validate_recording_archive(archive)

    with mock.patch("zipfile.ZipFile", side_effect=AssertionError("parsed the directory")):
        # A record is 47 bytes, so the archives hold 1,361 and 21,787 records.
        assert_linear_time(refuse, lambda length: _central_directory_archive(length // 47))
        # A scan of every 64th record is too sparse for the guard to see at 21,787
        # records, but it takes minutes at a million. The refusal reads only the
        # end of the archive, so it takes well under a millisecond of CPU time.
        archive = _central_directory_archive(1_000_000)
        started = time.process_time()
        refuse(archive)
        assert time.process_time() - started < 1.0


@pytest.mark.parametrize("entries,declared", [(MAX_FILES + 1, None), (20_000, 1)])
def test_a_directory_larger_than_the_member_limit_is_refused(entries, declared):
    from unittest import mock
    archive = _central_directory_archive(entries, declared, zip64=False)
    with mock.patch("zipfile.ZipFile", side_effect=AssertionError("parsed the directory")):
        with pytest.raises(ValueError):
            import_bundle(archive)


def test_a_ten_mebibyte_archive_still_imports():
    artifacts = {f"part-{index}.bin": bytes([index]) * (MAX_ARTIFACT // 4) for index in range(5)}
    manifest, data = import_bundle(export_bundle("recording", artifacts))
    assert len(data) == 5


@pytest.mark.parametrize("longer,refused", [(0, False), (1, True)])
def test_the_directory_size_bound_is_exact(longer, refused):
    # 1024 records of 46 + 210 bytes fill the 256 KiB bound exactly.
    archive = _central_directory_archive(MAX_FILES, declared=1, zip64=False,
                                         name_length=210, longer=longer)
    message = "Archive directory too large" if refused else "Invalid archive members"
    with pytest.raises(ValueError, match=message):
        import_bundle(archive)


@pytest.mark.parametrize("entries,refused", [(MAX_FILES, False), (MAX_FILES + 1, True)])
def test_the_declared_member_count_bound_is_exact(entries, refused):
    archive = _central_directory_archive(entries, zip64=False)
    message = "Archive directory too large" if refused else "Invalid archive members"
    with pytest.raises(ValueError, match=message):
        import_bundle(archive)


@pytest.mark.parametrize("prefix", [b"", b"x" * 47])
def test_a_zip64_archive_is_refused_even_when_small(prefix):
    import struct
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, 0, 1)
    end = struct.pack("<4s4H2LH", b"PK\x05\x06", 0, 0, 0, 0, 0, 0, 0)
    with pytest.raises(ValueError, match="ZIP64"):
        import_bundle(prefix + locator + end)


def test_an_empty_archive_reaches_the_member_checks():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w"):
        pass
    with pytest.raises(ValueError, match="Invalid archive members"):
        import_bundle(output.getvalue())


@pytest.mark.parametrize("data", [b"", b"no directory here", b"PK\x05\x06" + b"\0" * 17])
def test_an_archive_without_a_whole_end_record_is_invalid(data):
    with pytest.raises(ValueError, match="^Invalid archive$"):
        import_bundle(data)
