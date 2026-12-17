"""Sealing a run and writing its archive without a server (``anvil_schema.recording``).

The server uses these functions, and ``server/tests/test_shared_recording.py``
pins that they agree with its own model and event store. These tests pin what
each function does on its own, from this package alone.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import zipfile

import pytest

import anvil_schema.recording as recording
from anvil_schema.capture_policy import MARKER
from anvil_schema.sealing import IncompleteCapture

RUN = "0199b167-0000-7000-8000-0000000000a1"
STREAM = "0199b167-0000-7000-8000-0000000000b1"
OTHER_STREAM = "0199b167-0000-7000-8000-0000000000b2"
EVENT = "0199b167-0000-7000-8000-0000000000e1"
PARENT = "0199b167-0000-7000-8000-0000000000e0"
INVOCATION = "0199b167-0000-7000-8000-0000000000f1"
PROJECT = "0199b167-0000-7000-8000-0000000000c1"


def canonical(value) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()


def wire(**fields) -> dict:
    """An event as the SDK puts it on the wire."""
    event = {"schema_version": "1", "event_id": EVENT, "run_id": RUN, "stream_id": STREAM,
             "sequence": 3, "type": "tool.completed", "occurred_at": "2026-12-17T14:36:55.123Z",
             "trace_id": "0" * 31 + "1", "span_id": "a" * 16, "parent_event_ids": [PARENT],
             "invocation_id": INVOCATION,
             "payload": {"tool_name": "Bash", "result": {"stdout": "x", "n": 1.0}, "replay_safe": False}}
    return event | fields


class TestRequireStorable:
    @pytest.mark.parametrize("value", [
        "nul\x00", {"k": "nul\x00"}, {"nul\x00": 1}, ["ok", "nul\x00"], ("ok", "nul\x00"),
        {"a": [{"b": ("c", "\x00")}]},
    ])
    def test_a_nul_anywhere_is_refused(self, value):
        with pytest.raises(ValueError, match="^NUL characters cannot be stored$"):
            recording.require_storable(value)

    @pytest.mark.parametrize("value", [
        math.nan, math.inf, -math.inf, {"n": math.nan}, {"a": [1, (2, math.inf)]},
    ])
    def test_a_non_finite_number_is_refused(self, value):
        with pytest.raises(ValueError, match="^Non-finite numbers cannot be stored$"):
            recording.require_storable(value)

    @pytest.mark.parametrize("value", [
        None, True, 0, 1.5, -0.0, 1e308, "text", "", {"a": [1, "b", {"c": None}]}, [], {}, (),
    ])
    def test_storable_values_pass(self, value):
        assert recording.require_storable(value) is None

    def test_deep_nesting_does_not_exhaust_the_recursion_limit(self):
        node: object = "leaf\x00"
        for _ in range(20_000):
            node = {"n": [node]}
        with pytest.raises(ValueError, match="NUL"):
            recording.require_storable(node)


class TestEnforced:
    def test_a_redacted_payload_is_never_replay_safe(self):
        payload, safe = recording.enforced("tool.requested", {"api_key": "abcdefgh"}, True)
        assert payload == {"api_key": MARKER, "redactions": ["/api_key"], "replay_safe": False}
        assert safe is False

    @pytest.mark.parametrize("declared, legacy, expected", [
        (True, False, True), (False, True, False), (None, True, True), (None, False, False),
        (1, True, False), ("yes", True, False),
    ])
    def test_the_payload_flag_wins_over_the_legacy_field(self, declared, legacy, expected):
        payload = {"a": "b"} if declared is None else {"a": "b", "replay_safe": declared}
        _, safe = recording.enforced("tool.requested", payload, legacy)
        assert safe is expected

    def test_the_payload_is_scrubbed_and_the_input_untouched(self):
        original = {"note": "token=abcdefghij", "replay_safe": True}
        payload, safe = recording.enforced("message.created", original, False)
        assert payload["note"] == f"token={MARKER}" and safe is False
        assert original == {"note": "token=abcdefghij", "replay_safe": True}


class TestContentHash:
    def test_it_is_the_sha256_of_canonical_json(self):
        document = {"b": "caf\u00e9", "a": [1, {"d": 2, "c": 3}]}
        assert recording.content_hash(document) == hashlib.sha256(canonical(document)).digest()
        assert recording.content_hash(document) == hashlib.sha256(
            '{"a":[1,{"c":3,"d":2}],"b":"caf\u00e9"}'.encode()).digest()

    def test_key_order_does_not_matter_and_content_does(self):
        assert recording.content_hash({"a": 1, "b": 2}) == recording.content_hash({"b": 2, "a": 1})
        assert recording.content_hash({"a": 1}) != recording.content_hash({"a": 2})
        assert len(recording.content_hash({})) == 32


class TestEventDocument:
    def test_a_full_event_renders_every_field(self):
        assert recording.event_document(wire()) == {
            "schema_version": "1", "event_id": EVENT, "run_id": RUN, "stream_id": STREAM,
            "sequence": 3, "type": "tool.completed", "occurred_at": "2026-12-17T14:36:55.123000Z",
            "parent_event_ids": [PARENT],
            "payload": {"tool_name": "Bash", "result": {"stdout": "x", "n": 1.0}, "replay_safe": False},
            "replay_safe": False, "trace_id": "0" * 31 + "1", "span_id": "a" * 16,
            "invocation_id": INVOCATION}

    def test_absent_and_null_optional_fields_are_left_out_or_defaulted(self):
        event = wire(trace_id=None, span_id=None, invocation_id=None)
        del event["parent_event_ids"]
        document = recording.event_document(event)
        assert document["parent_event_ids"] == [] and document["replay_safe"] is False
        assert "trace_id" not in document and "span_id" not in document
        assert "invocation_id" not in document
        minimal = {k: v for k, v in wire().items()
                   if k not in {"trace_id", "span_id", "invocation_id", "parent_event_ids"}}
        assert set(recording.event_document(minimal)) == {
            "schema_version", "event_id", "run_id", "stream_id", "sequence", "type", "occurred_at",
            "parent_event_ids", "payload", "replay_safe"}

    def test_identifiers_are_normalised_to_lowercase(self):
        document = recording.event_document(wire(event_id=EVENT.upper(), invocation_id=INVOCATION.upper(),
                                                 parent_event_ids=[PARENT.upper()]))
        assert document["event_id"] == EVENT and document["invocation_id"] == INVOCATION
        assert document["parent_event_ids"] == [PARENT]

    @pytest.mark.parametrize("sent, rendered", [
        ("2026-12-17T14:36:55.123Z", "2026-12-17T14:36:55.123000Z"),
        ("2026-12-17T14:36:55z", "2026-12-17T14:36:55Z"),
        ("2026-12-17T14:36:55+00:00", "2026-12-17T14:36:55Z"),
        ("2026-12-17T14:36:55.5+02:00", "2026-12-17T14:36:55.500000+02:00"),
        ("2026-12-17T14:36:55-05:30", "2026-12-17T14:36:55-05:30"),
    ])
    def test_times_render_as_the_model_does(self, sent, rendered):
        assert recording.event_document(wire(occurred_at=sent))["occurred_at"] == rendered

    @pytest.mark.parametrize("kind", [
        "run.started", "run.completed", "run.failed", "message.created", "model.requested",
        "model.chunk", "model.completed", "model.failed", "tool.requested", "tool.completed",
        "tool.failed", "state.checkpoint", "capture.gap", "fault.applied",
    ])
    def test_every_event_type_is_accepted(self, kind):
        assert recording.event_document(wire(type=kind))["type"] == kind

    def test_sequence_zero_and_replay_safe_true_are_accepted(self):
        document = recording.event_document(wire(sequence=0, replay_safe=True))
        assert document["sequence"] == 0 and document["replay_safe"] is True

    @pytest.mark.parametrize("change, message", [
        ({"extra": 1}, "Invalid event fields"),
        ({"schema_version": "2"}, "Unsupported event schema version"),
        ({"schema_version": 1}, "Unsupported event schema version"),
        ({"sequence": -1}, "Invalid sequence"),
        ({"sequence": True}, "Invalid sequence"),
        ({"sequence": 1.0}, "Invalid sequence"),
        ({"sequence": "1"}, "Invalid sequence"),
        ({"type": "tool.exploded"}, "Invalid event type"),
        ({"type": "run.started.x"}, "Invalid event type"),
        ({"type": "xrun.started"}, "Invalid event type"),
        ({"type": None}, "Invalid event type"),
        ({"payload": []}, "Payload must be an object"),
        ({"payload": {"t": "nul\x00"}}, "NUL characters cannot be stored"),
        ({"payload": {"n": math.inf}}, "Non-finite numbers cannot be stored"),
        ({"replay_safe": "yes"}, "replay_safe must be a boolean"),
        ({"replay_safe": 1}, "replay_safe must be a boolean"),
        ({"parent_event_ids": PARENT}, "parent_event_ids must be a list"),
        ({"parent_event_ids": ["not-a-uuid"]}, None),
        ({"parent_event_ids": [1]}, "Expected UUIDv7"),
        ({"event_id": "0199b167-0000-4000-8000-0000000000e1"}, "Expected UUIDv7"),
        ({"run_id": 7}, "Expected UUIDv7"),
        ({"stream_id": "0199b167-0000-4000-8000-0000000000b1"}, "Expected UUIDv7"),
        ({"invocation_id": "0199b167-0000-4000-8000-0000000000f1"}, "Expected UUIDv7"),
        ({"occurred_at": "yesterday"}, None),
        ({"occurred_at": 1700000000}, "Expected an RFC 3339 time"),
        ({"occurred_at": "2026-12-17T14:36:55"}, "Expected a time with a UTC offset"),
        ({"trace_id": "0" * 31}, "Invalid trace_id"),
        ({"trace_id": "A" * 32}, "Invalid trace_id"),
        ({"trace_id": 1}, "Invalid trace_id"),
        ({"span_id": "a" * 17}, "Invalid span_id"),
        ({"span_id": "g" * 16}, "Invalid span_id"),
    ])
    def test_invalid_events_are_refused(self, change, message):
        with pytest.raises(ValueError) as raised:
            recording.event_document(wire(**change))
        if message is not None:
            assert str(raised.value) == message

    @pytest.mark.parametrize("missing", [
        "schema_version", "event_id", "run_id", "stream_id", "sequence", "type", "occurred_at", "payload",
    ])
    def test_every_required_field_is_required(self, missing):
        event = wire()
        del event[missing]
        with pytest.raises(ValueError, match="^Invalid event fields$"):
            recording.event_document(event)

    def test_a_non_mapping_is_refused(self):
        with pytest.raises(ValueError, match="^Invalid event fields$"):
            recording.event_document([("schema_version", "1")])


class TestEnforceEvent:
    def test_the_policy_scrubs_the_payload_and_clears_replay_safety(self):
        document = recording.event_document(wire(
            replay_safe=True, payload={"text": "Authorization: Bearer abcdefghijklmnop", "replay_safe": True}))
        enforced = recording.enforce_event(document)
        assert enforced == {**document, "replay_safe": False, "payload": {
            "text": f"Authorization: {MARKER}", "redactions": ["/text"], "replay_safe": False}}
        assert document["payload"]["text"].endswith("abcdefghijklmnop")

    def test_a_clean_event_keeps_its_declared_safety(self):
        document = recording.event_document(wire(replay_safe=False, payload={"a": 1, "replay_safe": True}))
        assert recording.enforce_event(document) == {**document, "replay_safe": True}
        document = recording.event_document(wire(replay_safe=True, payload={"a": 1}))
        assert recording.enforce_event(document) == document


# What PostgreSQL's jsonb gives back for each number the server writes with
# json.dumps (the same table as server/tests/test_shared_recording.py, which
# checks it against a real database).
JSONB_NUMBERS = [
    (1e20, 100000000000000000000), (-1e20, -100000000000000000000),
    (1.5e16, 15000000000000000), (1e16, 10000000000000000),
    (1.2345678901234568e20, 123456789012345680000),
    (1.7976931348623157e308, 17976931348623157 * 10 ** 292),
    (-0.0, 0.0), (0.0, 0.0), (1.0, 1.0), (-2.5, -2.5), (1e15, 1e15), (9999999999999998.0, 9999999999999998.0),
    (1.5e-7, 1.5e-7), (1e-5, 1e-5), (5e-324, 5e-324), (2.2250738585072014e-308, 2.2250738585072014e-308),
    (12345678.9, 12345678.9), (0, 0), (-7, -7), (10 ** 30, 10 ** 30), (True, True), (None, None),
    (1.25e17, 125000000000000000), (1.2345e-5, 1.2345e-5),
    # As many digits after the point as the exponent: still an integer.
    (1.0000000000000002e16, 10000000000000002),
]


class TestJsonbValue:
    @pytest.mark.parametrize("sent, read_back", JSONB_NUMBERS, ids=[repr(s)[:24] for s, _ in JSONB_NUMBERS])
    def test_numbers_are_what_jsonb_reads_back(self, sent, read_back):
        value = recording.jsonb_value({"n": sent, "list": [sent, {"deep": sent}], "text": "1e+20"})
        expected = {"n": read_back, "list": [read_back, {"deep": read_back}], "text": "1e+20"}
        assert canonical(value) == canonical(expected)
        assert type(value["n"]) is type(read_back)
        assert type(value["list"][1]["deep"]) is type(read_back)

    def test_negative_zero_reads_back_as_positive_zero(self):
        value = recording.jsonb_value(-0.0)
        assert value == 0.0 and math.copysign(1.0, value) == 1.0 and type(value) is float

    def test_strings_and_keys_are_unchanged(self):
        value = {"1e+20": "1e+20", "nested": [["a"], {}]}
        assert recording.jsonb_value(value) == value


class TestStoredDocument:
    def test_a_stored_event_has_every_field_with_times_in_utc(self):
        document = recording.event_document(wire(occurred_at="2026-12-17T16:36:55.5+02:00",
                                                 payload={"big": 1e20, "z": -0.0}))
        stored = recording.stored_document(document)
        assert canonical(stored) == canonical({
            "event_id": EVENT, "run_id": RUN, "stream_id": STREAM, "sequence": 3, "schema_version": "1",
            "type": "tool.completed", "occurred_at": "2026-12-17T14:36:55.500000+00:00",
            "trace_id": "0" * 31 + "1", "span_id": "a" * 16, "parent_event_ids": [PARENT],
            "invocation_id": INVOCATION, "payload": {"big": 10 ** 20, "z": 0.0}, "replay_safe": False})

    def test_a_document_without_parents_stores_an_empty_list(self):
        document = recording.event_document(wire())
        del document["parent_event_ids"]
        assert recording.stored_document(document)["parent_event_ids"] == []
        assert recording.sealed_summary([document], "1")[0]["parent_event_ids"] == []

    def test_absent_optional_fields_are_null(self):
        event = {k: v for k, v in wire().items()
                 if k not in {"trace_id", "span_id", "invocation_id", "parent_event_ids"}}
        stored = recording.stored_document(recording.event_document(event))
        assert stored["trace_id"] is None and stored["span_id"] is None
        assert stored["invocation_id"] is None and stored["parent_event_ids"] == []

    def test_a_stored_event_renders_back_to_the_same_document(self):
        document = recording.event_document(wire())
        assert recording.event_document(recording.stored_document(document)) == document


def run_events(*middle, stream=STREAM):
    """Stored documents of a complete one-stream run."""
    kinds = [("run.started", {"agent_name": "a"}), *middle, ("run.completed", {"outcome": "succeeded"})]
    ids = [f"0199b167-0000-7000-8000-{index:012x}" for index in range(1, len(kinds) + 1)]
    return [recording.stored_document(recording.enforce_event(recording.event_document(wire(
        event_id=ids[index], stream_id=stream, sequence=index, type=kind, payload=payload,
        parent_event_ids=[], invocation_id=None, replay_safe=True))))
        for index, (kind, payload) in enumerate(kinds)]


class TestSealedSummary:
    def test_version_one_attests_metadata_only(self):
        documents = [recording.event_document(wire()), recording.event_document(wire(
            invocation_id=None, parent_event_ids=[], replay_safe=True, sequence=4))]
        assert recording.sealed_summary(documents, "1") == [
            {"event_id": EVENT, "stream_id": STREAM, "sequence": 3, "type": "tool.completed",
             "parent_event_ids": [PARENT], "invocation_id": INVOCATION, "replay_safe": False},
            {"event_id": EVENT, "stream_id": STREAM, "sequence": 4, "type": "tool.completed",
             "parent_event_ids": [], "invocation_id": None, "replay_safe": True}]
        assert recording.sealed_summary(documents, None) == recording.sealed_summary(documents, "1")

    def test_version_two_adds_each_content_hash(self):
        document = recording.event_document(wire())
        [entry] = recording.sealed_summary([document], "2")
        assert entry["content_hash"] == recording.content_hash(document).hex()
        assert {k: v for k, v in entry.items() if k != "content_hash"} == \
            recording.sealed_summary([document], "1")[0]
        changed = recording.event_document(wire(payload={"other": 1}))
        assert recording.sealed_summary([changed], "2")[0]["content_hash"] != entry["content_hash"]


class TestSealRecording:
    def summary(self, events):
        return recording.sealed_summary([recording.event_document(e) for e in events], "2")

    def test_a_complete_run_seals_as_version_two(self):
        events = run_events(("message.created", {"role": "user", "content": "hi"}))
        artifacts = [{"id": "x", "name": "log", "content_type": "text/plain", "sha256": "0" * 64,
                      "size_bytes": 1}]
        manifest = recording.seal_recording(RUN, PROJECT, self.summary(events), [STREAM],
                                            artifacts=artifacts)
        assert manifest["schema_version"] == "2" and manifest["run_id"] == RUN
        assert manifest["project_id"] == PROJECT
        assert manifest["capture_completeness"] == "sealed_complete"
        assert manifest["execution_outcome"] == "succeeded"
        assert manifest["replay_eligibility"] == "eligible"
        assert manifest["event_count"] == 3 and manifest["stream_count"] == 1
        assert manifest["capture_gaps"] == [] and manifest["artifacts"] == artifacts
        assert manifest["artifacts"][0] is not artifacts[0]
        assert manifest["payload_sha256"] == hashlib.sha256(canonical(self.summary(events))).hexdigest()

    def test_a_redacted_run_is_ineligible(self):
        events = run_events(("message.created", {"role": "user", "content": "token=abcdefghijk"}))
        manifest = recording.seal_recording(RUN, PROJECT, self.summary(events), [STREAM])
        assert manifest["replay_eligibility"] == "ineligible" and manifest["artifacts"] == []

    @pytest.mark.parametrize("terminal", ["run.completed", "run.failed"])
    def test_a_stream_is_terminal_when_it_holds_a_terminal_event(self, terminal):
        events = run_events()
        events[-1]["type"] = terminal
        manifest = recording.seal_recording(RUN, PROJECT, self.summary(events), [STREAM])
        assert manifest["capture_completeness"] == "sealed_complete"

    def test_a_stream_without_a_terminal_event_is_incomplete(self):
        events = run_events()[:-1]
        with pytest.raises(IncompleteCapture, match="stream missing terminal"):
            recording.seal_recording(RUN, PROJECT, self.summary(events), [STREAM])
        manifest = recording.seal_recording(RUN, PROJECT, self.summary(events), [STREAM],
                                            acknowledge_incomplete=True)
        assert manifest["capture_completeness"] == "sealed_incomplete"

    def test_a_terminal_event_only_counts_for_its_own_stream(self):
        events = run_events() + run_events(stream=OTHER_STREAM)[:1]
        events[-1]["event_id"] = "0199b167-0000-7000-8000-0000000000ff"
        with pytest.raises(IncompleteCapture, match="stream missing terminal"):
            recording.seal_recording(RUN, PROJECT, self.summary(events), [STREAM, OTHER_STREAM])

    def test_no_streams_is_incomplete(self):
        with pytest.raises(IncompleteCapture):
            recording.seal_recording(RUN, PROJECT, self.summary(run_events()), [])


class TestManifestSha256:
    def test_it_is_the_digest_of_the_ascii_canonical_manifest(self):
        manifest = {"b": "caf\u00e9", "a": 1}
        assert recording.manifest_sha256(manifest) == hashlib.sha256(
            b'{"a":1,"b":"caf\\u00e9"}').hexdigest()


class TestArtifactNames:
    @pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a\\b", "a\x00b", "/"])
    def test_unsafe_names_are_refused(self, name):
        with pytest.raises(ValueError, match="^Unsafe artifact name$"):
            recording.validate_artifact_name(name)

    @pytest.mark.parametrize("name", ["a", "...", ".hidden", "log.txt", "a b"])
    def test_safe_names_pass(self, name):
        assert recording.validate_artifact_name(name) is None


def members(archive: bytes) -> dict[str, zipfile.ZipInfo]:
    with zipfile.ZipFile(io.BytesIO(archive)) as opened:
        return {info.filename: info for info in opened.infolist()}


def read(archive: bytes, name: str) -> bytes:
    with zipfile.ZipFile(io.BytesIO(archive)) as opened:
        return opened.read(name)


class TestExportBundle:
    def test_artifacts_are_stored_by_content_hash_with_a_manifest(self):
        bundle = recording.export_bundle("rec", {"b.txt": b"bee", "a.txt": b"ay"})
        a, b = hashlib.sha256(b"ay").hexdigest(), hashlib.sha256(b"bee").hexdigest()
        assert list(members(bundle)) == ["manifest.json", f"artifacts/{b}", f"artifacts/{a}"]
        assert read(bundle, "manifest.json") == json.dumps({
            "schema_version": "1", "recording_id": "rec", "artifacts": [
                {"name": "b.txt", "sha256": b, "size": 3, "media_type": "application/octet-stream"},
                {"name": "a.txt", "sha256": a, "size": 2, "media_type": "application/octet-stream"}]},
            sort_keys=True).encode()
        assert read(bundle, f"artifacts/{a}") == b"ay"

    def test_members_are_reproducible_deflated_and_owner_only(self):
        bundle = recording.export_bundle("rec", {"a": b"x" * 100}, {"k": "v"})
        assert bundle == recording.export_bundle("rec", {"a": b"x" * 100}, {"k": "v"})
        for info in members(bundle).values():
            assert info.date_time == recording.REPRODUCIBLE_ZIP_TIME
            assert info.compress_type == zipfile.ZIP_DEFLATED
            assert info.external_attr == 0o600 << 16

    def test_a_recording_is_written_and_attested(self):
        payload = {"z": "caf\u00e9", "a": [1]}
        bundle = recording.export_bundle("rec", {}, payload)
        body = canonical(payload)
        assert list(members(bundle)) == ["manifest.json", "recording.json"]
        assert read(bundle, "recording.json") == body
        manifest = json.loads(read(bundle, "manifest.json"))
        assert manifest == {"schema_version": "1", "recording_id": "rec", "artifacts": [],
                            "recording_sha256": hashlib.sha256(body).hexdigest(),
                            "recording_size": len(body)}

    def test_without_a_recording_there_is_no_recording_entry(self):
        manifest = json.loads(read(recording.export_bundle("rec", {}), "manifest.json"))
        assert "recording_sha256" not in manifest and "recording_size" not in manifest

    def test_an_empty_recording_id_is_refused(self):
        with pytest.raises(ValueError, match="^Invalid bundle metadata$"):
            recording.export_bundle("", {})

    def test_the_file_limit_counts_the_manifest_and_the_recording(self):
        names = {f"f{i}": str(i).encode() for i in range(recording.MAX_FILES - 1)}
        recording.export_bundle("rec", names)
        with pytest.raises(ValueError, match="^Invalid bundle metadata$"):
            recording.export_bundle("rec", names, {})
        recording.export_bundle("rec", dict(list(names.items())[:-1]), {})
        with pytest.raises(ValueError, match="^Invalid bundle metadata$"):
            recording.export_bundle("rec", {**names, "last": b"last"})

    def test_an_unsafe_artifact_name_is_refused(self):
        with pytest.raises(ValueError, match="^Unsafe artifact name$"):
            recording.export_bundle("rec", {"../x": b"x"})

    def test_duplicate_content_is_refused(self):
        with pytest.raises(ValueError, match="^Duplicate artifact content$"):
            recording.export_bundle("rec", {"a": b"same", "b": b"same"})

    def test_an_artifact_at_the_limit_passes_and_one_past_it_is_refused(self, monkeypatch):
        monkeypatch.setattr(recording, "MAX_ARTIFACT", 4)
        recording.export_bundle("rec", {"a": b"1234"})
        with pytest.raises(ValueError, match="^Artifact too large$"):
            recording.export_bundle("rec", {"a": b"12345"})

    def test_a_recording_over_its_share_of_the_bundle_is_refused(self, monkeypatch):
        # A recording may use what the bundle leaves after one largest artifact.
        body = len(canonical({"k": ""}))  # 8 bytes
        monkeypatch.setattr(recording, "MAX_ARTIFACT", recording.MAX_BUNDLE - body)
        recording.export_bundle("rec", {}, {"k": ""})
        with pytest.raises(ValueError, match="^Recording too large$"):
            recording.export_bundle("rec", {}, {"k": "x"})
        monkeypatch.setattr(recording, "MAX_ARTIFACT", recording.MAX_BUNDLE - body + 1)
        with pytest.raises(ValueError, match="^Recording too large$"):
            recording.export_bundle("rec", {}, {"k": ""})

    def test_a_bundle_over_the_limit_is_refused(self, monkeypatch):
        size = len(recording.export_bundle("rec", {"a": b"x"}))
        monkeypatch.setattr(recording, "MAX_BUNDLE", size)
        recording.export_bundle("rec", {"a": b"x"})
        monkeypatch.setattr(recording, "MAX_BUNDLE", size - 1)
        with pytest.raises(ValueError, match="^Bundle too large$"):
            recording.export_bundle("rec", {"a": b"x"})


class TestRecordingArchive:
    def test_the_archive_holds_the_manifest_its_digest_and_the_events(self):
        events = run_events(("message.created", {"role": "user", "content": "caf\u00e9"}))
        summary = recording.sealed_summary([recording.event_document(e) for e in events], "2")
        manifest = recording.seal_recording(RUN, PROJECT, summary, [STREAM])
        archive = recording.recording_archive("rec", RUN, manifest, events, {"log": b"log"})
        body = json.loads(read(archive, "recording.json"))
        assert body == {"schema_version": "1", "run_id": RUN, "manifest": manifest,
                        "manifest_sha256": recording.manifest_sha256(manifest), "events": events,
                        "events_sha256": hashlib.sha256(canonical(events)).hexdigest()}
        bundle_manifest = json.loads(read(archive, "manifest.json"))
        assert bundle_manifest["recording_id"] == "rec"
        assert [a["name"] for a in bundle_manifest["artifacts"]] == ["log"]

    def test_a_stored_manifest_digest_is_kept(self):
        archive = recording.recording_archive("rec", RUN, {"m": 1}, [], manifest_digest="d" * 64)
        body = json.loads(read(archive, "recording.json"))
        assert body["manifest_sha256"] == "d" * 64
        assert body["events_sha256"] == hashlib.sha256(b"[]").hexdigest()
        assert list(members(archive)) == ["manifest.json", "recording.json"]
