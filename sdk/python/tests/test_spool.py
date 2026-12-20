"""Opt-in crash-recovery spool (ANVIL-022).

The acceptance criterion is that corruption and crashes recover safely
without spilling raw secrets. These tests therefore spend most of their
effort on the failure side: truncated writes, tampered records, hostile
directory permissions, quota exhaustion, expiry, and a drain interrupted
part-way.
"""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path

import pytest

from anvil import (
    AnvilClient, CaptureError, ExporterConfig, RedactionPolicy, Response,
    Spool, SpoolConfig, SpoolError,
)
from anvil._spool import SPOOL_VERSION
from anvil._types import uuid7

SECRET = "sk-never-written-to-disk"


_STREAMS: dict[str, str] = {}


def event(run_id: str = "", *, payload: dict | None = None, type: str = "message.created",
          stream_id: str = "") -> dict:
    """A redacted event. A run's events share one stream unless ``stream_id`` says otherwise."""
    run_id = run_id or uuid7()
    return {
        "event_id": uuid7(),
        "run_id": run_id,
        "stream_id": stream_id or _STREAMS.setdefault(run_id, uuid7()),
        "sequence": 1,
        "type": type,
        "occurred_at": "2026-01-01T00:00:00.000Z",
        "parent_event_ids": [],
        "invocation_id": None,
        "payload": payload if payload is not None
        else {"role": "user", "content": "hello", "redactions": [], "replay_safe": True},
    }


@pytest.fixture()
def spool(tmp_path: Path) -> Spool:
    return Spool(SpoolConfig(directory=tmp_path / "spool"))


class TestOptIn:
    def test_a_client_spools_nothing_unless_asked(self) -> None:
        class Dead:
            def post(self, *args):
                raise CaptureError("down")

        client = AnvilClient(project_id=uuid7(), transport=Dead())
        assert client.spool is None

    def test_a_configured_client_creates_the_spool(self, tmp_path: Path) -> None:
        class Dead:
            def post(self, *args):
                raise CaptureError("down")

        directory = tmp_path / "opted-in"
        client = AnvilClient(project_id=uuid7(), transport=Dead(),
                             spool=SpoolConfig(directory=directory))
        assert client.spool is not None
        assert directory.is_dir()

    @pytest.mark.parametrize("config", [
        {"max_bytes": 0}, {"max_bytes": -1}, {"max_records": 0},
        {"max_age_seconds": 0}, {"max_age_seconds": -5}, {"max_bytes": 1.5},
    ])
    def test_an_impossible_limit_is_rejected(self, tmp_path: Path, config) -> None:
        with pytest.raises(ValueError):
            SpoolConfig(directory=tmp_path, **config)


class TestOnlyRedactedEvents:
    def test_an_unredacted_event_never_reaches_the_disk(self, spool, tmp_path) -> None:
        raw = event(payload={"role": "user", "content": SECRET})
        with pytest.raises(SpoolError):
            spool.store(raw)
        assert spool.status.records == 0
        assert SECRET not in _everything(spool.config.directory)

    def test_a_payload_that_is_not_an_object_is_refused(self, spool) -> None:
        with pytest.raises(SpoolError):
            spool.store({**event(), "payload": "oops"})

    def test_a_payload_missing_replay_safe_is_refused(self, spool) -> None:
        with pytest.raises(SpoolError):
            spool.store(event(payload={"content": "x", "redactions": []}))

    def test_a_redacted_event_is_accepted(self, spool) -> None:
        assert spool.store(event()) is True
        assert spool.status.records == 1

    def test_a_non_finite_payload_is_refused(self, spool) -> None:
        bad = event(payload={"content": float("inf"), "redactions": [], "replay_safe": True})
        with pytest.raises(SpoolError):
            spool.store(bad)

    def test_the_marker_is_what_is_written_for_a_redacted_field(self, spool) -> None:
        policy = RedactionPolicy()
        cleaned = policy.apply("message.created", {"role": "user", "content": SECRET})
        spool.store(event(payload=cleaned))
        written = _everything(spool.config.directory)
        assert SECRET not in written
        assert "[REDACTED]" in written


class TestPrivacy:
    def test_the_directory_is_private(self, spool) -> None:
        mode = spool.config.directory.lstat().st_mode
        assert not mode & (stat.S_IRWXG | stat.S_IRWXO)

    def test_every_record_is_private(self, spool) -> None:
        spool.store(event())
        for path in spool.config.directory.glob("*.event.json"):
            assert not path.lstat().st_mode & (stat.S_IRWXG | stat.S_IRWXO)

    def test_a_world_readable_directory_is_refused(self, tmp_path: Path) -> None:
        shared = tmp_path / "shared"
        shared.mkdir(mode=0o777)
        os.chmod(shared, 0o777)
        with pytest.raises(SpoolError):
            Spool(SpoolConfig(directory=shared))

    def test_a_symlinked_directory_is_refused(self, tmp_path: Path) -> None:
        target = tmp_path / "real"
        target.mkdir(mode=0o700)
        link = tmp_path / "link"
        link.symlink_to(target)
        with pytest.raises(SpoolError):
            Spool(SpoolConfig(directory=link))

    def test_a_file_where_the_directory_should_be_is_refused(self, tmp_path: Path) -> None:
        occupied = tmp_path / "occupied"
        occupied.write_text("not a directory")
        with pytest.raises(SpoolError):
            Spool(SpoolConfig(directory=occupied))


class TestQuotas:
    def test_a_full_spool_refuses_rather_than_evicting(self, tmp_path: Path) -> None:
        spool = Spool(SpoolConfig(directory=tmp_path / "s", max_records=2))
        first, second = event(), event()
        assert spool.store(first) and spool.store(second)
        assert spool.store(event()) is False
        assert spool.status.records == 2
        assert spool.status.refused == 1
        recovered = [item["event_id"] for _, item in spool.recover()]
        assert recovered == [first["event_id"], second["event_id"]]

    def test_a_byte_quota_is_enforced(self, tmp_path: Path) -> None:
        spool = Spool(SpoolConfig(directory=tmp_path / "s", max_bytes=1024))
        stored = 0
        while spool.store(event()):
            stored += 1
            assert stored < 50
        assert spool.status.bytes <= 1024
        assert spool.status.refused == 1

    def test_an_oversized_record_is_refused_without_writing(self, spool) -> None:
        huge = event(payload={"content": "x" * (300 * 1024), "redactions": [],
                              "replay_safe": True})
        assert spool.store(huge) is False
        assert spool.status.records == 0

    def test_refusal_is_reported_as_incomplete(self, tmp_path: Path) -> None:
        spool = Spool(SpoolConfig(directory=tmp_path / "s", max_records=1))
        spool.store(event())
        spool.store(event())
        assert spool.status.incomplete is True


class TestExpiry:
    def test_an_expired_record_is_deleted_unread(self, tmp_path: Path) -> None:
        spool = Spool(SpoolConfig(directory=tmp_path / "s", max_age_seconds=0.01))
        spool.store(event())
        time.sleep(0.05)
        assert list(spool.recover()) == []
        assert spool.status.records == 0
        assert spool.status.expired >= 1

    def test_a_fresh_record_survives_expiry(self, spool) -> None:
        spool.store(event())
        spool.expire()
        assert spool.status.records == 1

    def test_expiry_runs_before_a_quota_refusal(self, tmp_path: Path) -> None:
        spool = Spool(SpoolConfig(directory=tmp_path / "s", max_records=1,
                                  max_age_seconds=0.01))
        spool.store(event())
        time.sleep(0.05)
        assert spool.store(event()) is True
        assert spool.status.records == 1


class TestCorruption:
    def _one(self, spool: Spool) -> Path:
        spool.store(event())
        return next(iter(spool.config.directory.glob("*.event.json")))

    def test_a_truncated_record_is_dropped(self, spool) -> None:
        path = self._one(spool)
        data = path.read_bytes()
        path.write_bytes(data[: len(data) // 2])
        assert list(spool.recover()) == []
        assert spool.status.corrupt == 1
        assert not path.exists()

    def test_a_record_with_no_trailing_newline_is_dropped(self, spool) -> None:
        path = self._one(spool)
        path.write_bytes(path.read_bytes().rstrip(b"\n"))
        assert list(spool.recover()) == []
        assert spool.status.corrupt == 1

    def test_a_tampered_event_fails_its_digest(self, spool) -> None:
        path = self._one(spool)
        record = json.loads(path.read_bytes())
        record["event"]["payload"]["content"] = "injected"
        path.write_bytes(json.dumps(record).encode() + b"\n")
        assert list(spool.recover()) == []
        assert spool.status.corrupt == 1

    def test_a_record_from_another_version_is_dropped(self, spool) -> None:
        path = self._one(spool)
        record = json.loads(path.read_bytes())
        record["spool_version"] = SPOOL_VERSION + "0"
        path.write_bytes(json.dumps(record).encode() + b"\n")
        assert list(spool.recover()) == []

    def test_garbage_is_dropped(self, spool) -> None:
        path = self._one(spool)
        path.write_bytes(b"\x00\xff not json at all\n")
        assert list(spool.recover()) == []
        assert spool.status.corrupt == 1

    def test_a_record_smuggling_an_unredacted_payload_is_dropped(self, spool) -> None:
        path = self._one(spool)
        smuggled = event(payload={"content": SECRET})
        body = json.dumps(smuggled, ensure_ascii=True, separators=(",", ":")).encode()
        import hashlib
        path.write_bytes(json.dumps({
            "spool_version": SPOOL_VERSION,
            "sha256": hashlib.sha256(body).hexdigest(),
            "event": smuggled,
        }).encode() + b"\n")
        assert list(spool.recover()) == []

    def test_corruption_is_never_quoted_in_an_error(self, spool) -> None:
        path = self._one(spool)
        path.write_bytes(SECRET.encode() + b"\n")
        for _ in spool.recover():
            pass
        assert spool.status.corrupt == 1

    def test_a_partial_write_left_by_a_crash_is_cleaned_up(self, spool) -> None:
        leftover = spool.config.directory / "crashed.partial"
        leftover.write_bytes(b'{"incomplete":')
        spool.store(event())
        assert len(list(spool.recover())) == 1
        assert not leftover.exists()

    def test_one_corrupt_record_does_not_hide_the_others(self, spool) -> None:
        good_first = event()
        spool.store(good_first)
        existing = set(spool.config.directory.glob("*.event.json"))
        spool.store(event())
        bad = next(iter(
            set(spool.config.directory.glob("*.event.json")) - existing
        ))
        bad.write_bytes(b"corrupt\n")
        good_last = event()
        spool.store(good_last)
        recovered = [item["event_id"] for _, item in spool.recover()]
        assert recovered == [good_first["event_id"], good_last["event_id"]]
        assert spool.status.corrupt == 1


class TestRecoveryAndDrain:
    def test_records_are_recovered_oldest_first(self, spool) -> None:
        ordered = [event() for _ in range(5)]
        for item in ordered:
            spool.store(item)
        assert [item["event_id"] for _, item in spool.recover()] == \
            [item["event_id"] for item in ordered]

    def test_a_recovered_record_stays_until_released(self, spool) -> None:
        spool.store(event())
        path, _ = next(iter(spool.recover()))
        assert path.exists()
        spool.release(path)
        assert not path.exists()
        assert spool.status.records == 0

    def test_a_drain_sends_and_deletes_what_was_accepted(self, spool) -> None:
        run = uuid7()
        for _ in range(3):
            spool.store(event(run))
        transport = _Accepting()
        assert spool.drain(transport) == 3
        assert spool.status.records == 0
        assert spool.status.drained == 3
        assert len(transport.calls) == 1
        assert transport.calls[0][0] == f"/runs/{run}/events:batch"

    def test_a_drain_scopes_batches_to_the_project(self, spool) -> None:
        run, project = uuid7(), uuid7()
        spool.store(event(run))
        transport = _Accepting()
        assert spool.drain(transport, project_id=project) == 1
        assert transport.calls[0][0] == f"/runs/{run}/events:batch?project_id={project}"

    def test_a_drain_groups_by_run(self, spool) -> None:
        first, second = uuid7(), uuid7()
        spool.store(event(first))
        spool.store(event(second))
        transport = _Accepting()
        assert spool.drain(transport) == 2
        assert len(transport.calls) == 2

    def test_a_drain_never_mixes_a_runs_streams_in_one_batch(self, spool) -> None:
        # Issue #506: the server answers 400 to a batch holding more than one
        # stream_id, so a new batch starts whenever (run_id, stream_id) changes.
        run, first, second = uuid7(), uuid7(), uuid7()
        stored = [event(run, stream_id=stream) for stream in (first, first, second, second, first)]
        for item in stored:
            assert spool.store(item)
        transport = _Accepting()
        assert spool.drain(transport) == 5
        batches = [json.loads(body)["events"] for _, body, _, _ in transport.calls]
        assert [[e["event_id"] for e in batch] for batch in batches] == [
            [stored[0]["event_id"], stored[1]["event_id"]],
            [stored[2]["event_id"], stored[3]["event_id"]],
            [stored[4]["event_id"]]]
        assert [{e["stream_id"] for e in batch} for batch in batches] == [
            {first}, {second}, {first}]
        assert {path for path, _, _, _ in transport.calls} == {f"/runs/{run}/events:batch"}
        assert spool.status.records == 0
        assert spool.status.drained == 5

    def test_a_drain_splits_on_the_run_even_when_the_stream_id_repeats(self, spool) -> None:
        one, two, stream = uuid7(), uuid7(), uuid7()
        for run in (one, one, two):
            assert spool.store(event(run, stream_id=stream))
        transport = _Accepting()
        assert spool.drain(transport) == 3
        assert [(path, len(json.loads(body)["events"])) for path, body, _, _ in transport.calls] == [
            (f"/runs/{one}/events:batch", 2), (f"/runs/{two}/events:batch", 1)]

    def test_a_stream_batch_is_still_bounded_by_max_batch(self, spool) -> None:
        run, first, second = uuid7(), uuid7(), uuid7()
        for stream in (first, first, first, second, second):
            spool.store(event(run, stream_id=stream))
        transport = _Accepting()
        assert spool.drain(transport, max_batch=2) == 5
        assert [len(json.loads(body)["events"]) for _, body, _, _ in transport.calls] == [2, 1, 2]

    def test_a_failed_drain_keeps_everything_it_did_not_confirm(self, spool) -> None:
        run = uuid7()
        for _ in range(2):
            spool.store(event(run))
        transport = _Failing()
        assert spool.drain(transport) == 0
        assert spool.status.records == 2

    def test_a_rejected_acknowledgement_is_not_treated_as_success(self, spool) -> None:
        spool.store(event())
        assert spool.drain(_Lying()) == 0
        assert spool.status.records == 1

    def test_a_drain_is_bounded_by_its_batch_size(self, spool) -> None:
        run = uuid7()
        for _ in range(5):
            spool.store(event(run))
        transport = _Accepting()
        assert spool.drain(transport, max_batch=2) == 5
        assert len(transport.calls) == 3

    def test_a_drain_respects_the_request_body_limit(self, spool) -> None:
        class BodyLimited(_Accepting):
            def post(self, path, body, key, timeout):
                if len(body) > 4 * 1024 * 1024:
                    return Response(413, {}, b"")
                return super().post(path, body, key, timeout)

        run = uuid7()
        ids = []
        for _ in range(17):
            item = event(run)
            # Sixteen events alone fit in 4 MiB, but their JSON envelope does not.
            size = len(json.dumps(item, separators=(",", ":")).encode())
            item["payload"]["content"] += "x" * (256 * 1024 - size)
            assert spool.store(item)
            ids.append(item["event_id"])

        transport = BodyLimited()
        assert spool.drain(transport) == len(ids)
        assert [e["event_id"] for _, body, _, _ in transport.calls
                for e in json.loads(body)["events"]] == ids
        assert spool.status.records == 0

    def test_a_drain_scales_its_timeout_with_the_batch_like_the_exporter(self, spool) -> None:
        # A batch near 4 MiB takes the server well over a second to ingest
        # (issue #492), so a drain request gets the exporter's per-MiB time;
        # the caller's timeout (default 5 s) stays the floor (issue #494).
        mib = 1024 * 1024
        small_run, large_run = uuid7(), uuid7()
        spool.store(event(small_run))
        for _ in range(15):
            item = event(large_run)
            size = len(json.dumps(item, separators=(",", ":")).encode())
            item["payload"]["content"] += "x" * (256 * 1024 - size)
            assert spool.store(item)

        transport = _Accepting()
        assert spool.drain(transport) == 16
        timeouts = {path.split("/")[2]: (len(body), timeout)
                    for path, body, _, timeout in transport.calls}
        assert timeouts[small_run][1] == 5.0
        size, timeout = timeouts[large_run]
        assert size > 3.5 * mib
        assert timeout == ExporterConfig(request_timeout=5.0).timeout_for(size)
        assert timeout == 2.0 * size / mib
        assert timeout > 7.0

    def test_a_drain_timeout_keeps_the_callers_floor_and_can_be_flat(self, tmp_path) -> None:
        mib = 1024 * 1024

        def timeouts(**options) -> list[tuple[int, float]]:
            spool = Spool(SpoolConfig(directory=tmp_path / str(len(list(tmp_path.iterdir())))))
            run = uuid7()
            for _ in range(15):
                item = event(run)
                size = len(json.dumps(item, separators=(",", ":")).encode())
                item["payload"]["content"] += "x" * (256 * 1024 - size)
                assert spool.store(item)
            transport = _Accepting()
            assert spool.drain(transport, **options) == 15
            return [(len(body), timeout) for _, body, _, timeout in transport.calls]

        [(size, timeout)] = timeouts(timeout=30.0)
        assert size > 3.5 * mib and timeout == 30.0
        [(size, timeout)] = timeouts(timeout=1.0, timeout_per_mib=5.0)
        assert timeout == 5.0 * size / mib
        [(_, timeout)] = timeouts(timeout_per_mib=0.0)
        assert timeout == 5.0

    @pytest.mark.parametrize("options", [
        {"timeout_per_mib": -1.0}, {"timeout_per_mib": float("nan")},
        {"timeout_per_mib": float("inf")},
    ])
    def test_an_impossible_drain_timeout_rate_is_rejected(self, spool, options) -> None:
        spool.store(event())
        transport = _Accepting()
        with pytest.raises(ValueError):
            spool.drain(transport, **options)
        assert transport.calls == []
        assert spool.status.records == 1

    def test_a_drain_uses_a_fresh_idempotency_key_per_batch(self, spool) -> None:
        for _ in range(2):
            spool.store(event())
        transport = _Accepting()
        spool.drain(transport)
        keys = [key for _, _, key, _ in transport.calls]
        assert len(set(keys)) == len(keys)

    def test_an_invalid_batch_size_is_rejected(self, spool) -> None:
        with pytest.raises(ValueError):
            spool.drain(_Accepting(), max_batch=0)

    def test_draining_an_empty_spool_sends_nothing(self, spool) -> None:
        transport = _Accepting()
        assert spool.drain(transport) == 0
        assert transport.calls == []


class TestExporterIntegration:
    def test_a_permanently_failed_export_survives_the_process(self, tmp_path: Path) -> None:
        directory = tmp_path / "spool"
        client = AnvilClient(
            project_id=uuid7(), transport=_Failing(),
            exporter=ExporterConfig(max_attempts=1, request_timeout=0.1),
            spool=SpoolConfig(directory=directory),
        )
        with client.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            run.message("user", "hello")
            for _ in range(200):
                if client.spool.status.records:
                    break
                time.sleep(0.01)
        with pytest.raises(CaptureError):
            client.close()
        assert client.spool.status.records >= 1
        # A later process reads the same directory and finds the evidence.
        later = Spool(SpoolConfig(directory=directory))
        recovered = [item for _, item in later.recover()]
        assert any(item["type"] == "message.created" for item in recovered)

    def test_spooled_evidence_is_still_redacted(self, tmp_path: Path) -> None:
        directory = tmp_path / "spool"
        client = AnvilClient(
            project_id=uuid7(), transport=_Failing(),
            exporter=ExporterConfig(max_attempts=1, request_timeout=0.1),
            spool=SpoolConfig(directory=directory),
        )
        with client.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            run.message("user", f"my key is {SECRET}")
            for _ in range(200):
                if client.spool.status.records:
                    break
                time.sleep(0.01)
        with pytest.raises(CaptureError):
            client.close()
        assert client.spool.status.records >= 1
        assert SECRET not in _everything(directory)

    def test_a_spool_failure_never_becomes_a_capture_failure(self, tmp_path: Path) -> None:
        directory = tmp_path / "spool"
        client = AnvilClient(
            project_id=uuid7(), transport=_Failing(),
            exporter=ExporterConfig(max_attempts=1, request_timeout=0.1),
            spool=SpoolConfig(directory=directory, max_records=1),
        )
        with client.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            for index in range(5):
                run.message("user", f"message {index}")
            time.sleep(0.2)
        with pytest.raises(CaptureError):
            client.close()
        assert client.status.incomplete
        assert client.spool.status.records <= 1


class TestDrainAfterAnOutage:
    """Spooled events must fit the stream the server holds when they are drained."""

    def _outage(self, tmp_path: Path) -> tuple[Path, str]:
        directory = tmp_path / "spool"
        transport = _UpThenDown()
        client = AnvilClient(
            project_id=uuid7(), transport=transport,
            exporter=ExporterConfig(max_attempts=1, max_retry_delay=0.05),
            spool=SpoolConfig(directory=directory),
        )
        run_id = uuid7()
        with client.run("agent", run_id=run_id, stream_id=uuid7()) as run:
            client.flush(5)
            for index in range(3):
                run.message("user", f"message {index}")
                _wait_for(lambda: client.spool.status.records == index + 1)
        _wait_for(lambda: client.spool.status.records == 4)
        with pytest.raises(CaptureError):
            client.close(timeout=0.2)
        return directory, run_id

    def test_spooled_events_carry_the_sequence_the_server_refused(self, tmp_path) -> None:
        directory, _ = self._outage(tmp_path)
        recovered = [item for _, item in Spool(SpoolConfig(directory=directory)).recover()]
        # The outage's gap marker was refused too, so close() spooled it
        # (issue #507): a drain must not report the stream as complete.
        assert [(item["sequence"], item["type"]) for item in recovered] == [
            (1, "message.created"), (1, "message.created"), (1, "message.created"),
            (1, "run.completed"), (1, "capture.gap"),
        ]

    def test_a_drain_renumbers_each_stream_contiguously(self, tmp_path) -> None:
        directory, run_id = self._outage(tmp_path)
        transport = _Accepting()
        # The drain delivers every event the gap marker counts, so it
        # resolves the gap rather than sending it (issue #514).
        assert Spool(SpoolConfig(directory=directory)).drain(transport) == 4
        sent = [e for _, body, _, _ in transport.calls for e in json.loads(body)["events"]]
        assert [(e["sequence"], e["type"]) for e in sent] == [
            (1, "message.created"), (2, "message.created"), (3, "message.created"),
            (4, "run.completed"),
        ]
        assert [e["payload"]["content"] for e in sent[:3]] == [
            "[REDACTED]", "[REDACTED]", "[REDACTED]"]
        assert {e["run_id"] for e in sent} == {run_id}

    def test_a_failed_drain_resends_the_same_bytes(self, tmp_path) -> None:
        directory, _ = self._outage(tmp_path)
        spool = Spool(SpoolConfig(directory=directory))
        failing = _Recording503()
        assert spool.drain(failing) == 0
        accepting = _Accepting()
        assert spool.drain(accepting) == 4
        assert accepting.calls[0][1] == failing.calls[0][1]
        assert spool.drain(_Accepting()) == 0

    def test_renumbering_keeps_each_record_intact_and_its_age(self, spool) -> None:
        run, stream = uuid7(), uuid7()
        for sequence in (5, 5, 9):
            spool.store({**event(run), "stream_id": stream, "sequence": sequence})
        paths = [path for path, _ in spool.recover()]
        old = time.time() - 3600
        for path in paths:
            os.utime(path, (old, old))
        assert spool.drain(_Failing()) == 0
        recovered = list(spool.recover())
        assert [path for path, _ in recovered] == paths
        assert [item["sequence"] for _, item in recovered] == [5, 6, 7]
        assert all(abs(path.stat().st_mtime - old) < 1 for path in paths)
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in paths)
        assert spool.status.corrupt == 0

    @pytest.mark.parametrize("failure", ["mkstemp", "utime"])
    def test_a_record_that_cannot_be_renumbered_stops_the_drain_unchanged(
            self, spool, monkeypatch, failure) -> None:
        import anvil._spool as module
        run, stream = uuid7(), uuid7()
        for _ in range(2):
            spool.store({**event(run), "stream_id": stream, "sequence": 1})
        before = sorted(path.read_bytes() for path, _ in spool.recover())

        def broken(*args, **kwargs):
            raise OSError("disk unavailable")

        owner = module.tempfile if failure == "mkstemp" else module.os
        monkeypatch.setattr(owner, failure, broken)
        transport = _Accepting()
        assert spool.drain(transport) == 0
        assert transport.calls == []
        assert list(spool.config.directory.glob("*.partial")) == []
        monkeypatch.undo()
        assert sorted(path.read_bytes() for path, _ in spool.recover()) == before

    def test_streams_are_renumbered_independently(self, spool) -> None:
        run, first, second = uuid7(), uuid7(), uuid7()
        for stream, sequence in ((first, 3), (second, 7), (first, 3), (second, 8)):
            spool.store({**event(run), "stream_id": stream, "sequence": sequence})
        transport = _Accepting()
        assert spool.drain(transport) == 4
        sent = [(e["stream_id"], e["sequence"]) for _, body, _, _ in transport.calls
                for e in json.loads(body)["events"]]
        assert sent == [(first, 3), (second, 7), (first, 4), (second, 8)]


class _UpThenDown:
    """Accepts the first event batch, then answers 503 to every later one."""

    def __init__(self) -> None:
        self.batches = 0

    def post(self, path, body, key, timeout):
        self.batches += 1
        if self.batches > 1:
            return Response(503, {}, b"")
        count = len(json.loads(body)["events"])
        return Response(200, {}, json.dumps({"accepted": count, "duplicates": 0}).encode())


class _Recording503:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes, str, float]] = []

    def post(self, path, body, key, timeout):
        self.calls.append((path, body, key, timeout))
        return Response(503, {}, b"")


def _wait_for(condition) -> None:
    deadline = time.monotonic() + 5
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        time.sleep(0.005)


class _Accepting:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bytes, str, float]] = []

    def post(self, path, body, key, timeout):
        self.calls.append((path, body, key, timeout))
        count = len(json.loads(body)["events"])
        return Response(200, {}, json.dumps({"accepted": count, "duplicates": 0}).encode())


class _Failing:
    def post(self, path, body, key, timeout):
        if path.endswith("/runs"):
            return Response(201, {}, json.dumps({"id": uuid7()}).encode())
        raise CaptureError("transport is down")


class _Lying:
    def post(self, path, body, key, timeout):
        return Response(200, {}, json.dumps({"accepted": 99, "duplicates": 0}).encode())


def _everything(directory: Path) -> str:
    return "".join(
        path.read_bytes().decode("utf-8", "replace")
        for path in directory.rglob("*") if path.is_file()
    )


class _AnswersOneRunWith(_Accepting):
    """Answers ``status`` for one run and accepts every other run."""

    def __init__(self, run_id: str, status: int) -> None:
        super().__init__()
        self.run_id, self.status = run_id, status

    def post(self, path, body, key, timeout):
        if f"/runs/{self.run_id}/" in path:
            self.calls.append((path, body, key, timeout))
            return Response(self.status, {}, b"")
        return super().post(path, body, key, timeout)


def _posted_runs(transport) -> list[str]:
    return [json.loads(body)["events"][0]["run_id"] for _, body, _, _ in transport.calls]


class TestPermanentRejection:
    PROJECT = "0192f2c4-0000-7000-8000-000000000001"

    @staticmethod
    def three_runs(spool) -> list[str]:
        runs = [uuid7(), uuid7(), uuid7()]
        for run in runs:
            assert spool.store(event(run))
        return runs

    @pytest.mark.parametrize("status", [400, 409, 422])
    def test_a_rejected_run_is_skipped_and_the_others_are_delivered(self, spool, status) -> None:
        first, second, third = self.three_runs(spool)
        transport = _AnswersOneRunWith(first, status)
        assert spool.drain(transport, project_id=self.PROJECT) == 2
        assert _posted_runs(transport) == [first, second, third]
        assert spool.status.rejected == 1
        assert spool.status.records == 0
        assert spool.status.drained == 2
        assert spool.status.incomplete is True

    @pytest.mark.parametrize("status", [400, 409, 422])
    def test_a_rejected_stream_does_not_take_the_runs_other_stream_down(
            self, spool, status) -> None:
        run, good, bad = uuid7(), uuid7(), uuid7()
        for stream in (bad, bad, good, good):
            assert spool.store(event(run, stream_id=stream))

        class RefusesOneStream(_Accepting):
            def post(self, path, body, key, timeout):
                if bad in {e["stream_id"] for e in json.loads(body)["events"]}:
                    self.calls.append((path, body, key, timeout))
                    return Response(status, {}, b"")
                return super().post(path, body, key, timeout)

        transport = RefusesOneStream()
        assert spool.drain(transport, project_id=self.PROJECT) == 2
        assert [{e["stream_id"] for e in json.loads(body)["events"]}
                for _, body, _, _ in transport.calls] == [{bad}, {good}]
        assert spool.status.rejected == 2
        assert spool.status.drained == 2
        assert spool.status.records == 0

    def test_a_rejected_record_is_never_posted_again(self, spool) -> None:
        first, _, _ = self.three_runs(spool)
        spool.drain(_AnswersOneRunWith(first, 409), project_id=self.PROJECT)
        again = _AnswersOneRunWith(first, 409)
        assert spool.drain(again, project_id=self.PROJECT) == 0
        assert again.calls == []
        assert spool.status.rejected == 1

    @pytest.mark.parametrize("status", [401, 403, 404, 408, 413, 429, 500, 503])
    def test_a_transient_failure_stops_the_drain_and_keeps_every_record(self, spool, status) -> None:
        first, _, _ = self.three_runs(spool)
        transport = _AnswersOneRunWith(first, status)
        assert spool.drain(transport, project_id=self.PROJECT) == 0
        assert _posted_runs(transport) == [first]
        assert spool.status.records == 3
        assert spool.status.rejected == 0
        assert spool.status.incomplete is False

    @pytest.mark.parametrize("status", [400, 409, 422])
    def test_a_drain_without_project_id_never_discards_records(self, spool, status) -> None:
        # The server answers 400 to every batch that lacks project_id, so the
        # answer says nothing about the records: keep them for a retry.
        first, _, _ = self.three_runs(spool)
        transport = _AnswersOneRunWith(first, status)
        assert spool.drain(transport) == 0
        assert _posted_runs(transport) == [first]
        assert spool.status.records == 3
        assert spool.status.rejected == 0
        assert spool.status.incomplete is False

    @pytest.mark.parametrize("project_id", ["my-project", "", "0192F2C4-0000-7000-8000-000000000001",
                                            "6ba7b810-9dad-11d1-80b4-00c04fd430c8"])
    def test_a_malformed_project_id_is_refused_before_any_request(self, spool, project_id) -> None:
        # The server answers 400 to a malformed project_id before reading the
        # batch, which the drain would otherwise take as a content rejection.
        self.three_runs(spool)
        transport = _Accepting()
        with pytest.raises(ValueError):
            spool.drain(transport, project_id=project_id)
        assert transport.calls == []
        assert spool.status.records == 3
        assert spool.status.rejected == 0

    def test_a_wrong_base_url_answering_404_keeps_every_record(self, spool) -> None:
        self.three_runs(spool)

        class NotFound(_Accepting):
            def post(self, path, body, key, timeout):
                self.calls.append((path, body, key, timeout))
                return Response(404, {}, b"")

        transport = NotFound()
        assert spool.drain(transport, project_id=self.PROJECT) == 0
        assert len(transport.calls) == 1
        assert spool.status.records == 3
        assert spool.status.rejected == 0


class _Unanswering:
    """A server that accepts connections and never answers them."""

    def __init__(self) -> None:
        import socket
        import threading

        self.listener = socket.create_server(("127.0.0.1", 0))
        self.connections: list = []
        self.thread = threading.Thread(target=self._accept, daemon=True)
        self.thread.start()

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            self.connections.append(connection)

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.listener.getsockname()[1]}/v1"

    def close(self) -> None:
        self.listener.close()
        for connection in self.connections:
            connection.close()


def _spooled_events(spool) -> list[dict]:
    return [item for _, item in spool.recover() if item["type"] != "capture.gap"]


class TestCloseDuringAnOutage:
    def test_every_event_still_queued_at_close_is_spooled(self, tmp_path: Path) -> None:
        from anvil import CaptureIncomplete, HTTPTransport

        server = _Unanswering()
        try:
            client = AnvilClient(project_id=uuid7(), transport=HTTPTransport(server.endpoint, "key"),
                                 spool=SpoolConfig(directory=tmp_path / "spool"),
                                 redaction=RedactionPolicy(allow=("/content",)))
            emitted = []
            for number in range(4):
                with client.run(f"agent-{number}", run_id=uuid7(), stream_id=uuid7()) as run:
                    for index in range(5):
                        emitted.append(run.message("user", f"message {index}"))
            with pytest.raises(CaptureIncomplete):
                client.close(5)
            deadline = time.monotonic() + 2
            while len(_spooled_events(client.spool)) < 28 and time.monotonic() < deadline:
                time.sleep(0.05)
            spooled = _spooled_events(client.spool)
            assert len(spooled) == 28
            assert set(emitted) <= {item["event_id"] for item in spooled}
            assert len({item["event_id"] for item in spooled}) == 28
        finally:
            server.close()

    def test_without_a_spool_close_still_reports_the_queued_events(self) -> None:
        from anvil import CaptureIncomplete, HTTPTransport

        server = _Unanswering()
        try:
            client = AnvilClient(project_id=uuid7(), transport=HTTPTransport(server.endpoint, "key"),
                                 redaction=RedactionPolicy(allow=("/content",)))
            for number in range(4):
                with client.run(f"agent-{number}", run_id=uuid7(), stream_id=uuid7()) as run:
                    for index in range(5):
                        run.message("user", f"message {index}")
            with pytest.raises(CaptureIncomplete):
                client.close(5)
            assert client.status.buffered_events > 0
            assert client.status.incomplete
        finally:
            server.close()


class _HoldsEventBatches:
    """Answers run creation at once and holds every event batch until its request times out."""

    def __init__(self) -> None:
        import threading

        self.entered = threading.Event()
        self.never = threading.Event()

    def post(self, path, body, key, timeout):
        if path.endswith("/runs"):
            return Response(201, {}, json.dumps({"id": uuid7()}).encode())
        self.entered.set()
        self.never.wait(timeout)
        raise CaptureError("test transport timeout")


class TestSpoolKeepsSequenceOrderAtClose:
    @pytest.mark.parametrize("request_timeout", [1.0, 60.0])
    def test_the_in_flight_batch_is_spooled_before_the_queued_rest_of_its_run(
            self, tmp_path: Path, request_timeout: float) -> None:
        from anvil import CaptureIncomplete

        transport = _HoldsEventBatches()
        client = AnvilClient(project_id=uuid7(), transport=transport,
                             exporter=ExporterConfig(request_timeout=request_timeout),
                             spool=SpoolConfig(directory=tmp_path / "spool"),
                             redaction=RedactionPolicy(allow=("/content",)))
        with client.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            # The worker takes run.started (sequence 0) as a batch on its own.
            assert transport.entered.wait(5)
            for index in range(5):
                run.message("user", f"message {index}")
        with pytest.raises(CaptureIncomplete):
            client.close(0.5)
        # Everything is on disk when close() returns, even while the in-flight
        # request is still pending, and in the order a drain must send it.
        spooled = _spooled_events(client.spool)
        assert [item["sequence"] for item in spooled] == list(range(7))
        # The worker, giving up on the in-flight request later, adds nothing.
        transport.never.set()
        client._exporter._thread.join(5)
        assert [item["sequence"] for item in _spooled_events(client.spool)] == list(range(7))


class _AcceptsThenHolds:
    """Accepts event batches until told to hold, then holds each until its request times out."""

    def __init__(self) -> None:
        import threading

        self.holding = False
        self.entered = threading.Event()
        self.never = threading.Event()
        self.sequences: list[int] = []

    def post(self, path, body, key, timeout):
        if path.endswith("/runs"):
            return Response(201, {}, json.dumps({"id": uuid7()}).encode())
        if self.holding:
            self.entered.set()
            self.never.wait(timeout)
            raise CaptureError("test transport timeout")
        events = json.loads(body)["events"]
        self.sequences += [item["sequence"] for item in events]
        return Response(200, {}, json.dumps({"accepted": len(events), "duplicates": 0}).encode())


class TestCloseSpoolsAtWireSequences:
    def test_events_spooled_at_close_continue_the_wire_sequence_past_a_local_hole(
            self, tmp_path: Path) -> None:
        from anvil import CaptureIncomplete

        transport = _AcceptsThenHolds()
        client = AnvilClient(project_id=uuid7(), transport=transport,
                             exporter=ExporterConfig(request_timeout=60.0),
                             spool=SpoolConfig(directory=tmp_path / "spool"),
                             redaction=RedactionPolicy(allow=("/content",)))
        with client.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            # Too large to send: it and its gap marker take local sequences
            # 1 and 2, but on the wire the gap is 1, so the server expects 2.
            run.message("user", "x" * 300_000)
            with pytest.raises(CaptureIncomplete):
                client.flush(5)
            assert transport.sequences == [0, 1]
            transport.holding = True
            run.message("user", "in flight")
            assert transport.entered.wait(5)
            run.message("user", "queued")
        with pytest.raises(CaptureIncomplete):
            client.close(0.5)
        spooled = _spooled_events(client.spool)
        assert [(item["sequence"], item["type"]) for item in spooled] == [
            (2, "message.created"), (3, "message.created"), (4, "run.completed")]
        transport.never.set()
        client._exporter._thread.join(5)
        assert [item["sequence"] for item in _spooled_events(client.spool)] == [2, 3, 4]
        # So a drain sends them where the server's copy of the stream ends.
        accepting = _Accepting()
        assert Spool(SpoolConfig(directory=tmp_path / "spool")).drain(accepting) == 3
        assert [e["sequence"] for _, body, _, _ in accepting.calls
                for e in json.loads(body)["events"]] == [2, 3, 4]


class TestWorkerAndCloseSpoolABatchOnce:
    def test_close_in_the_window_after_the_worker_spools_a_failed_batch_adds_nothing(
            self, tmp_path: Path) -> None:
        import threading

        class FailsBatches:
            def post(self, path, body, key, timeout):
                if path.endswith("/runs"):
                    return Response(201, {}, json.dumps({"id": uuid7()}).encode())
                raise CaptureError("network down")

        client = AnvilClient(project_id=uuid7(), transport=FailsBatches(),
                             exporter=ExporterConfig(max_attempts=1),
                             spool=SpoolConfig(directory=tmp_path / "spool"),
                             redaction=RedactionPolicy(allow=("/content",)))
        exporter = client._exporter
        real, worker = exporter._condition, exporter._thread
        stored, triggered = threading.Event(), threading.Event()
        original_store = client.spool.store

        def store(event, **options):
            if threading.current_thread() is worker:
                stored.set()
            return original_store(event, **options)

        client.spool.store = store

        class Window:
            """Runs close()'s spooling step right after the worker leaves the block that spooled."""

            def __enter__(self):
                return real.__enter__()

            def __exit__(self, *exc):
                result = real.__exit__(*exc)
                if (threading.current_thread() is worker and stored.is_set()
                        and not triggered.is_set()):
                    triggered.set()
                    exporter._spool_queued()
                return result

            def __getattr__(self, name):
                return getattr(real, name)

        exporter._condition = Window()
        with client.run("agent", run_id=uuid7(), stream_id=uuid7()):
            pass
        with pytest.raises(CaptureError):
            client.close(5)
        assert triggered.is_set()
        spooled = _spooled_events(client.spool)
        # Each event once. Their sequences are wire sequences, which depend on
        # whether the worker sent run.started's gap marker before run.completed.
        assert [item["type"] for item in spooled] == ["run.started", "run.completed"]
        assert len({item["event_id"] for item in spooled}) == 2
        # Each gap marker once too, and every lost event counted once.
        gaps = _spooled_gaps(client.spool)
        assert len({gap["event_id"] for gap in gaps}) == len(gaps)
        assert sum(gap["payload"]["expected_count"] for gap in gaps) == 2


def _spooled_stream(spool) -> list[tuple[int, str]]:
    return [(item["sequence"], item["type"]) for _, item in spool.recover()]


def _spooled_gaps(spool) -> list[dict]:
    return [item for _, item in spool.recover() if item["type"] == "capture.gap"]


def _received(transport: _Accepting) -> list[dict]:
    return [e for _, body, _, _ in transport.calls for e in json.loads(body)["events"]]


class _HoldsGaps:
    """Accepts event batches; holds a ``capture.gap`` batch until released, then fails it."""

    def __init__(self) -> None:
        import threading

        self.entered = threading.Event()
        self.release = threading.Event()
        self.gap_attempts = 0

    def post(self, path, body, key, timeout):
        if path.endswith("/runs"):
            return Response(201, {}, json.dumps({"id": uuid7()}).encode())
        events = json.loads(body)["events"]
        if events[0]["type"] == "capture.gap":
            self.gap_attempts += 1
            self.entered.set()
            self.release.wait(timeout)
            raise CaptureError("test transport timeout")
        return Response(200, {}, json.dumps({"accepted": len(events), "duplicates": 0}).encode())


class _FailsGaps:
    """Accepts event batches and fails every ``capture.gap`` batch with an ambiguous error."""

    def __init__(self) -> None:
        self.received: list[dict] = []

    def post(self, path, body, key, timeout):
        if path.endswith("/runs"):
            return Response(201, {}, json.dumps({"id": uuid7()}).encode())
        events = json.loads(body)["events"]
        if events[0]["type"] == "capture.gap":
            raise CaptureError("network down")
        self.received += events
        return Response(200, {}, json.dumps({"accepted": len(events), "duplicates": 0}).encode())


class TestCloseSpoolsGapMarkers:
    """Issue #507: a gap marker the server has not acknowledged survives close() in the spool."""

    @pytest.fixture(autouse=True)
    def _restore_run_context(self):
        # Several tests enter a run without exiting it, so the run is still
        # open at close(). Restore the context they leave set, or every later
        # test in the process sees their run as the current one.
        from anvil._client import _CURRENT, _SCOPE

        current, scope = _CURRENT.set(None), _SCOPE.set(None)
        yield
        _SCOPE.reset(scope)
        _CURRENT.reset(current)

    def test_gap_pending_at_close_is_spooled_in_stream_order_and_drained(
            self, tmp_path: Path) -> None:
        from anvil import CaptureIncomplete

        transport = _AcceptsThenHolds()
        client = AnvilClient(project_id=uuid7(), transport=transport,
                             exporter=ExporterConfig(request_timeout=60.0),
                             spool=SpoolConfig(directory=tmp_path / "spool"),
                             redaction=RedactionPolicy(allow=("/content",)))
        with client.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            client.flush(5)
            assert transport.sequences == [0]
            transport.holding = True
            run.message("user", "in flight")
            assert transport.entered.wait(5)
            # Dropped as too large; its gap marker waits behind the queue.
            run.message("user", "x" * 300_000)
            run.message("user", "after")
        assert client.status.pending_gaps == 1
        with pytest.raises(CaptureIncomplete):
            client.close(0.5)
        # The marker sits where the event was lost: after the in-flight
        # message, before the one captured after it.
        assert _spooled_stream(client.spool) == [
            (1, "message.created"), (2, "capture.gap"), (3, "message.created"), (4, "run.completed")]
        [gap] = _spooled_gaps(client.spool)
        assert gap["payload"]["after_sequence"] == 1
        assert gap["payload"]["reason"] == "size_limit"
        assert gap["payload"]["expected_count"] == 1
        # It has not reached the server, so it still counts as pending.
        assert client.status.pending_gaps == 1
        assert client.status.incomplete
        # Spooling again (a second close) adds nothing.
        client._exporter._spool_queued()
        transport.never.set()
        client._exporter._thread.join(5)
        assert not client._exporter._thread.is_alive()
        # The in-flight message then failed, so the worker spooled its own
        # marker (issue #514); a drain resolves it, since close() spooled the message.
        assert [gap["payload"]["reason"] for gap in _spooled_gaps(client.spool)] == [
            "size_limit", "exporter_failure"]
        accepting = _Accepting()
        assert Spool(SpoolConfig(directory=tmp_path / "spool")).drain(accepting) == 4
        assert [(e["sequence"], e["type"]) for e in _received(accepting)] == [
            (1, "message.created"), (2, "capture.gap"), (3, "message.created"), (4, "run.completed")]
        assert _received(accepting)[1]["payload"]["after_sequence"] == 1

    def test_gap_spooled_at_close_points_at_the_wire_sequence_before_it(
            self, tmp_path: Path) -> None:
        from anvil import CaptureIncomplete

        transport = _AcceptsThenHolds()
        client = AnvilClient(project_id=uuid7(), transport=transport,
                             exporter=ExporterConfig(request_timeout=60.0),
                             spool=SpoolConfig(directory=tmp_path / "spool"),
                             redaction=RedactionPolicy(allow=("/content",)))
        with client.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            # A delivered gap leaves a hole in the local numbers, so local and
            # wire sequences differ from here on.
            run.message("user", "x" * 300_000)
            with pytest.raises(CaptureIncomplete):
                client.flush(5)
            assert transport.sequences == [0, 1]
            transport.holding = True
            run.message("user", "in flight")
            assert transport.entered.wait(5)
            run.message("user", "x" * 300_000)
            run.message("user", "y" * 300_000)
            run.message("user", "after")
        with pytest.raises(CaptureIncomplete):
            client.close(0.5)
        assert _spooled_stream(client.spool) == [
            (2, "message.created"), (3, "capture.gap"), (4, "message.created"), (5, "run.completed")]
        [gap] = _spooled_gaps(client.spool)
        assert gap["payload"]["after_sequence"] == 2
        assert gap["payload"]["expected_count"] == 2
        transport.never.set()
        client._exporter._thread.join(5)

    def test_gap_pending_at_close_with_nothing_queued_follows_the_last_event(
            self, tmp_path: Path) -> None:
        from anvil import CaptureIncomplete

        transport = _AcceptsThenHolds()
        client = AnvilClient(project_id=uuid7(), transport=transport,
                             exporter=ExporterConfig(request_timeout=60.0),
                             spool=SpoolConfig(directory=tmp_path / "spool"),
                             redaction=RedactionPolicy(allow=("/content",)))
        run = client.run("agent", run_id=uuid7(), stream_id=uuid7()).__enter__()
        client.flush(5)
        transport.holding = True
        run.message("user", "in flight")
        assert transport.entered.wait(5)
        run.message("user", "x" * 300_000)
        with pytest.raises(CaptureIncomplete):
            client.close(0.5)
        assert _spooled_stream(client.spool) == [(1, "message.created"), (2, "capture.gap")]
        assert _spooled_gaps(client.spool)[0]["payload"]["after_sequence"] == 1
        transport.never.set()
        client._exporter._thread.join(5)

    def test_gaps_of_two_streams_each_follow_their_own_stream(self, tmp_path: Path) -> None:
        from anvil import CaptureIncomplete

        transport = _AcceptsThenHolds()
        client = AnvilClient(project_id=uuid7(), transport=transport,
                             exporter=ExporterConfig(request_timeout=60.0),
                             spool=SpoolConfig(directory=tmp_path / "spool"),
                             redaction=RedactionPolicy(allow=("/content",)))
        first = client.run("agent", run_id=uuid7(), stream_id=uuid7()).__enter__()
        second = client.run("agent", run_id=uuid7(), stream_id=uuid7()).__enter__()
        client.flush(5)
        transport.holding = True
        first.message("user", "in flight")
        assert transport.entered.wait(5)
        second.message("user", "second before")
        first.message("user", "x" * 300_000)
        second.message("user", "x" * 300_000)
        first.message("user", "first after")
        second.message("user", "second after")
        with pytest.raises(CaptureIncomplete):
            client.close(0.5)
        by_run: dict[str, list[tuple[int, str, object]]] = {}
        for _, item in client.spool.recover():
            by_run.setdefault(item["run_id"], []).append(
                (item["sequence"], item["type"], item["payload"].get("after_sequence")))
        assert by_run[first.run_id] == [
            (1, "message.created", None), (2, "capture.gap", 1), (3, "message.created", None)]
        assert by_run[second.run_id] == [
            (1, "message.created", None), (2, "capture.gap", 1), (3, "message.created", None)]
        transport.never.set()
        client._exporter._thread.join(5)

    def test_gap_in_flight_at_close_is_spooled_once(self, tmp_path: Path) -> None:
        from anvil import CaptureIncomplete

        transport = _HoldsGaps()
        client = AnvilClient(project_id=uuid7(), transport=transport,
                             exporter=ExporterConfig(request_timeout=60.0, max_attempts=1),
                             spool=SpoolConfig(directory=tmp_path / "spool"),
                             redaction=RedactionPolicy(allow=("/content",)))
        with client.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            run.message("user", "x" * 300_000)
            # The worker sends the marker once the queue is empty, and holds it.
            assert transport.entered.wait(5)
        with pytest.raises(CaptureIncomplete):
            client.close(0.5)
        assert _spooled_stream(client.spool) == [(1, "capture.gap"), (2, "run.completed")]
        assert _spooled_gaps(client.spool)[0]["payload"]["after_sequence"] == 0
        # Spooled, not delivered: it still counts as a pending gap.
        assert client.status.pending_gaps == 1
        # The request now fails; the worker must not spool the marker again.
        transport.release.set()
        client._exporter._thread.join(5)
        assert not client._exporter._thread.is_alive()
        assert transport.gap_attempts == 1
        assert _spooled_stream(client.spool) == [(1, "capture.gap"), (2, "run.completed")]
        accepting = _Accepting()
        assert Spool(SpoolConfig(directory=tmp_path / "spool")).drain(accepting) == 2
        assert [(e["sequence"], e["type"]) for e in _received(accepting)] == [
            (1, "capture.gap"), (2, "run.completed")]

    def test_gap_that_fails_to_send_is_spooled_not_dropped(self, tmp_path: Path) -> None:
        from anvil import CaptureIncomplete

        transport = _FailsGaps()
        client = AnvilClient(project_id=uuid7(), transport=transport,
                             exporter=ExporterConfig(max_attempts=1),
                             spool=SpoolConfig(directory=tmp_path / "spool"),
                             redaction=RedactionPolicy(allow=("/content",)))
        run = client.run("agent", run_id=uuid7(), stream_id=uuid7()).__enter__()
        run.message("user", "x" * 300_000)
        with pytest.raises(CaptureIncomplete):
            client.flush(5)
        assert client.status.failed_batches == 1
        [gap] = _spooled_gaps(client.spool)
        assert gap["sequence"] == 1 and gap["payload"]["after_sequence"] == 0
        assert gap["payload"]["reason"] == "size_limit"
        with pytest.raises(CaptureIncomplete):
            client.close(1)
        # close() does not spool it a second time.
        assert _spooled_stream(client.spool) == [(1, "capture.gap")]

    def test_gap_the_worker_spools_after_a_failed_send_still_counts_as_pending(
            self, tmp_path: Path) -> None:
        from anvil import CaptureIncomplete

        transport = _FailsGaps()
        client = AnvilClient(project_id=uuid7(), transport=transport,
                             exporter=ExporterConfig(max_attempts=1),
                             spool=SpoolConfig(directory=tmp_path / "spool"),
                             redaction=RedactionPolicy(allow=("/content",)))
        with client.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            run.message("user", "x" * 300_000)
            with pytest.raises(CaptureIncomplete):
                client.flush(5)
            assert len(_spooled_gaps(client.spool)) == 1
            # Spooled, not delivered: the server has no record of the loss.
            assert client.status.pending_gaps == 1
        with pytest.raises(CaptureIncomplete):
            client.close(1)
        # close() neither spools nor counts it a second time.
        assert len(_spooled_gaps(client.spool)) == 1
        assert client.status.pending_gaps == 1

    def test_spooling_a_gap_writes_none_of_the_dropped_payload(self, tmp_path: Path) -> None:
        from anvil import CaptureIncomplete

        transport = _AcceptsThenHolds()
        client = AnvilClient(project_id=uuid7(), transport=transport,
                             exporter=ExporterConfig(request_timeout=60.0),
                             spool=SpoolConfig(directory=tmp_path / "spool"),
                             redaction=RedactionPolicy(allow=("/content",)))
        run = client.run("agent", run_id=uuid7(), stream_id=uuid7()).__enter__()
        client.flush(5)
        transport.holding = True
        run.message("user", "in flight")
        assert transport.entered.wait(5)
        # Content is allowed through redaction, so only the drop keeps it off
        # disk: the marker carries the stream's identifiers, never the payload.
        dropped = "dropped-payload-canary"
        run.message("user", dropped + "x" * 300_000)
        with pytest.raises(CaptureIncomplete):
            client.close(0.5)
        [gap] = _spooled_gaps(client.spool)
        assert set(gap["payload"]) == {
            "after_sequence", "reason", "expected_count", "redactions", "replay_safe"}
        assert dropped not in _everything(tmp_path / "spool")
        transport.never.set()
        client._exporter._thread.join(5)

    def test_without_a_spool_close_still_reports_the_pending_gap(self) -> None:
        from anvil import CaptureIncomplete

        transport = _AcceptsThenHolds()
        client = AnvilClient(project_id=uuid7(), transport=transport,
                             exporter=ExporterConfig(request_timeout=60.0),
                             redaction=RedactionPolicy(allow=("/content",)))
        run = client.run("agent", run_id=uuid7(), stream_id=uuid7()).__enter__()
        client.flush(5)
        transport.holding = True
        run.message("user", "in flight")
        assert transport.entered.wait(5)
        run.message("user", "x" * 300_000)
        with pytest.raises(CaptureIncomplete):
            client.close(0.5)
        assert client.status.pending_gaps == 1
        transport.never.set()
        client._exporter._thread.join(5)


class TestDrainRenumbersGapMarkers:
    def test_a_gap_marker_moved_by_renumbering_keeps_pointing_at_the_event_before_it(
            self, tmp_path: Path) -> None:
        spool = Spool(SpoolConfig(directory=tmp_path / "spool"))
        run_id = uuid7()
        # Two failed sends of the same wire number, then a marker spooled by close().
        spool.store(event(run_id) | {"sequence": 5})
        time.sleep(0.002)
        spool.store(event(run_id) | {"sequence": 5})
        time.sleep(0.002)
        gap = event(run_id, type="capture.gap", payload={
            "after_sequence": 5, "reason": "size_limit", "expected_count": 1,
            "redactions": [], "replay_safe": False})
        spool.store(gap | {"sequence": 6})
        accepting = _Accepting()
        assert spool.drain(accepting) == 3
        sent = _received(accepting)
        assert [e["sequence"] for e in sent] == [5, 6, 7]
        assert sent[2]["payload"]["after_sequence"] == 6

    def test_a_gap_marker_after_an_earlier_point_is_left_alone(self, tmp_path: Path) -> None:
        spool = Spool(SpoolConfig(directory=tmp_path / "spool"))
        run_id = uuid7()
        spool.store(event(run_id) | {"sequence": 5})
        time.sleep(0.002)
        gap = event(run_id, type="capture.gap", payload={
            "after_sequence": 2, "reason": "unknown", "redactions": [], "replay_safe": False})
        spool.store(gap | {"sequence": 9})
        accepting = _Accepting()
        assert spool.drain(accepting) == 2
        sent = _received(accepting)
        assert [e["sequence"] for e in sent] == [5, 6]
        assert sent[1]["payload"]["after_sequence"] == 2


def _marker(run_id: str, stream_id: str, sequence: int, count: int) -> dict:
    return {**event(run_id, stream_id=stream_id, type="capture.gap", payload={
        "after_sequence": sequence - 1, "reason": "exporter_failure", "expected_count": count,
        "redactions": [], "replay_safe": False}), "sequence": sequence}


class _AcceptsThen503(_Accepting):
    """Accepts the first ``accepted`` batches and answers 503 to every later one."""

    def __init__(self, accepted: int) -> None:
        super().__init__()
        self.accepted = accepted

    def post(self, path, body, key, timeout):
        if len(self.calls) >= self.accepted:
            return Response(503, {}, b"")
        return super().post(path, body, key, timeout)


class _RejectsFirst(_Accepting):
    """Answers 422 to the first batch and accepts every later one."""

    def post(self, path, body, key, timeout):
        if not self.calls:
            self.calls.append((path, body, key, timeout))
            return Response(422, {}, b"")
        return super().post(path, body, key, timeout)


class TestDrainResolvesGaps:
    """Issue #514: a gap whose every lost event the drain delivers is resolved, never sent."""

    def _outage(self, spool, *, lost: int = 2, after: int = 1, resolves=None):
        run, stream = uuid7(), uuid7()
        events = [{**event(run, stream_id=stream), "sequence": 5} for _ in range(lost)]
        for item in events:
            spool.store(item)
        marker = _marker(run, stream, 5, lost)
        spool.store(marker, resolves=[item["event_id"] for item in events]
                    if resolves is None else resolves)
        later = [{**event(run, stream_id=stream), "sequence": 6} for _ in range(after)]
        for item in later:
            spool.store(item)
        return events, marker, later

    def test_gap_is_resolved_when_the_drain_delivers_every_event_it_counts(self, spool) -> None:
        events, marker, later = self._outage(spool)
        accepting = _Accepting()
        assert spool.drain(accepting) == 3
        sent = _received(accepting)
        assert [(e["event_id"], e["sequence"]) for e in sent] == [
            (events[0]["event_id"], 5), (events[1]["event_id"], 6), (later[0]["event_id"], 7)]
        status = spool.status
        assert (status.records, status.drained, status.resolved) == (0, 3, 1)
        assert not status.incomplete

    def test_events_after_a_resolved_gap_close_up_its_sequence(self, spool) -> None:
        events, _, _ = self._outage(spool, after=0)
        other = _marker(events[0]["run_id"], events[0]["stream_id"], 6, 1)
        spool.store(other)
        accepting = _Accepting()
        assert spool.drain(accepting) == 3
        sent = _received(accepting)
        assert [(e["type"], e["sequence"]) for e in sent] == [
            ("message.created", 5), ("message.created", 6), ("capture.gap", 7)]
        # It still points at the event before it.
        assert sent[2]["payload"]["after_sequence"] == 6
        assert spool.status.resolved == 1

    def test_gap_with_an_event_missing_from_the_spool_is_sent(self, spool) -> None:
        events, marker, _ = self._outage(spool)
        [path] = [path for path, item in spool.recover() if item["event_id"] == events[0]["event_id"]]
        spool.release(path)
        accepting = _Accepting()
        assert spool.drain(accepting) == 3
        sent = _received(accepting)
        assert [(e["type"], e["sequence"]) for e in sent] == [
            ("message.created", 5), ("capture.gap", 6), ("message.created", 7)]
        assert sent[1]["event_id"] == marker["event_id"]
        assert spool.status.resolved == 0

    def test_gap_counting_a_drop_that_was_never_spooled_is_sent(self, spool) -> None:
        events, marker, _ = self._outage(spool, resolves=[])
        spool.release(next(path for path, item in spool.recover()
                           if item["event_id"] == marker["event_id"]))
        spool.store(marker, resolves=[events[0]["event_id"]])
        accepting = _Accepting()
        assert spool.drain(accepting) == 4
        assert [e["type"] for e in _received(accepting)].count("capture.gap") == 1
        assert spool.status.resolved == 0

    def test_gap_whose_events_were_rejected_is_sent(self, spool) -> None:
        events, marker, later = self._outage(spool)
        transport = _RejectsFirst()
        assert spool.drain(transport, project_id=uuid7()) == 2
        sent = [e for _, body, _, _ in transport.calls[1:] for e in json.loads(body)["events"]]
        assert [(e["event_id"], e["sequence"]) for e in sent] == [
            (marker["event_id"], 7), (later[0]["event_id"], 8)]
        assert (spool.status.rejected, spool.status.resolved) == (2, 0)

    def test_failed_drain_keeps_the_gap_resolvable_by_the_next(self, spool) -> None:
        self._outage(spool)
        assert spool.drain(_Recording503()) == 0
        assert spool.status.records == 4
        accepting = _Accepting()
        assert spool.drain(accepting) == 3
        assert [e["sequence"] for e in _received(accepting)] == [5, 6, 7]
        assert spool.status.resolved == 1

    def test_partial_drain_leaves_the_gap_unresolved(self, spool) -> None:
        events, marker, _ = self._outage(spool)
        assert spool.drain(_AcceptsThen503(1), max_batch=1) == 1
        accepting = _Accepting()
        assert spool.drain(accepting) == 3
        sent = _received(accepting)
        # The first event is no longer in the spool, so nothing proves the
        # server holds it: the gap is sent rather than resolved.
        assert [(e["event_id"], e["sequence"]) for e in sent] == [
            (events[1]["event_id"], 6), (marker["event_id"], 7), (sent[2]["event_id"], 8)]
        assert spool.status.resolved == 0

    def test_gap_stays_when_the_later_records_cannot_move_up(self, spool, monkeypatch) -> None:
        run, stream = uuid7(), uuid7()
        events = [{**event(run, stream_id=stream), "sequence": number} for number in (5, 6)]
        for item in events:
            spool.store(item)
        marker = _marker(run, stream, 7, 2)
        spool.store(marker, resolves=[item["event_id"] for item in events])
        spool.store({**event(run, stream_id=stream), "sequence": 8})
        monkeypatch.setattr(spool, "_rewrite", lambda *args: False)
        assert spool.drain(_Accepting()) == 2
        assert [item["event_id"] for _, item in spool.recover()][0] == marker["event_id"]
        assert (spool.status.records, spool.status.resolved) == (2, 0)

    def test_resolves_on_an_ordinary_event_is_ignored(self, spool) -> None:
        run, stream = uuid7(), uuid7()
        first = {**event(run, stream_id=stream), "sequence": 0}
        spool.store(first)
        odd = {**event(run, stream_id=stream, payload={
            "expected_count": 1, "redactions": [], "replay_safe": True}), "sequence": 1}
        spool.store(odd, resolves=[first["event_id"]])
        accepting = _Accepting()
        assert spool.drain(accepting) == 2
        assert spool.status.resolved == 0

    def test_malformed_resolves_is_ignored_and_the_gap_sent(self, spool) -> None:
        events, marker, _ = self._outage(spool, after=0)
        [path] = [path for path, item in spool.recover() if item["event_id"] == marker["event_id"]]
        record = json.loads(path.read_bytes())
        assert record["resolves"] == [item["event_id"] for item in events]
        for bogus in ("x", [1, 2]):
            path.write_bytes(json.dumps({**record, "resolves": bogus}).encode() + b"\n")
            assert [item["event_id"] for _, item in spool.recover()][-1] == marker["event_id"]
        accepting = _Accepting()
        assert spool.drain(accepting) == 3
        assert _received(accepting)[2]["event_id"] == marker["event_id"]
        assert (spool.status.corrupt, spool.status.resolved) == (0, 0)

    def test_a_record_without_resolves_has_no_resolves_key(self, spool) -> None:
        spool.store({**event(), "sequence": 0})
        [(path, _)] = list(spool.recover())
        assert "resolves" not in json.loads(path.read_bytes())


class TestExporterSpoolsResolvableGaps:
    @pytest.fixture(autouse=True)
    def _restore_run_context(self):
        # Some tests enter a run without exiting it; restore the context they leave set.
        from anvil._client import _CURRENT, _SCOPE

        current, scope = _CURRENT.set(None), _SCOPE.set(None)
        yield
        _SCOPE.reset(scope)
        _CURRENT.reset(current)

    def test_gap_of_a_batch_close_spooled_before_it_failed_is_spooled_once(
            self, tmp_path: Path) -> None:
        from anvil import CaptureIncomplete

        transport = _HoldsEventBatches()
        client = AnvilClient(project_id=uuid7(), transport=transport,
                             spool=SpoolConfig(directory=tmp_path / "spool"),
                             redaction=RedactionPolicy(allow=("/content",)))
        with client.run("agent", run_id=uuid7(), stream_id=uuid7()) as run:
            assert transport.entered.wait(5)
            run.message("user", "queued")
        with pytest.raises(CaptureIncomplete):
            client.close(0.3)
        assert _spooled_gaps(client.spool) == []
        # The in-flight run.started fails only after close() spooled it.
        transport.never.set()
        client._exporter._thread.join(5)
        [gap] = _spooled_gaps(client.spool)
        assert (gap["payload"]["reason"], gap["payload"]["expected_count"]) == ("exporter_failure", 1)
        assert client.status.pending_gaps == 1
        assert client._exporter._gaps == {}
        client._exporter._spool_queued()
        assert len(_spooled_gaps(client.spool)) == 1
        # close() spooled the event the marker counts, so a full drain resolves it.
        accepting = _Accepting()
        assert Spool(SpoolConfig(directory=tmp_path / "spool")).drain(accepting) == 3
        assert [e["type"] for e in _received(accepting)] == [
            "run.started", "message.created", "run.completed"]

    def test_outage_then_full_drain_resolves_the_gap(self, tmp_path: Path) -> None:
        directory, run_id = TestDrainAfterAnOutage()._outage(tmp_path)
        spool = Spool(SpoolConfig(directory=directory))
        accepting = _Accepting()
        assert spool.drain(accepting) == 4
        assert [(e["sequence"], e["type"]) for e in _received(accepting)] == [
            (1, "message.created"), (2, "message.created"), (3, "message.created"),
            (4, "run.completed")]
        assert (spool.status.records, spool.status.resolved) == (0, 1)

    def test_gap_that_also_counts_an_unspooled_drop_is_never_resolved(
            self, tmp_path: Path) -> None:
        from anvil import CaptureIncomplete

        directory = tmp_path / "spool"
        client = AnvilClient(project_id=uuid7(), transport=_Recording503(),
                             exporter=ExporterConfig(max_attempts=1, max_retry_delay=0.05),
                             spool=SpoolConfig(directory=directory),
                             redaction=RedactionPolicy(allow=("/content",)))
        run = client.run("agent", run_id=uuid7(), stream_id=uuid7()).__enter__()
        _wait_for(lambda: client.spool.status.records == 1)
        run.message("user", "x" * 300_000)
        with pytest.raises(CaptureIncomplete):
            client.close(0.3)
        [gap] = _spooled_gaps(client.spool)
        assert gap["payload"]["expected_count"] == 2
        accepting = _Accepting()
        spool = Spool(SpoolConfig(directory=directory))
        assert spool.drain(accepting) == 2
        assert [e["type"] for e in _received(accepting)] == ["run.started", "capture.gap"]
        assert spool.status.resolved == 0

    @pytest.mark.parametrize("hold", [True, False], ids=["in_flight", "failed"])
    def test_gap_marker_spooled_after_its_send_names_its_events(
            self, tmp_path: Path, hold: bool) -> None:
        import threading

        from anvil import CaptureIncomplete

        entered, never = threading.Event(), threading.Event()

        class RefusesEventsFailsGaps:
            def post(self, path, body, key, timeout):
                if json.loads(body)["events"][0]["type"] != "capture.gap":
                    return Response(503, {}, b"")
                entered.set()
                if hold:
                    never.wait(timeout)
                raise CaptureError("network down")

        client = AnvilClient(project_id=uuid7(), transport=RefusesEventsFailsGaps(),
                             exporter=ExporterConfig(max_attempts=1, request_timeout=60.0),
                             spool=SpoolConfig(directory=tmp_path / "spool"))
        client.run("agent", run_id=uuid7(), stream_id=uuid7()).__enter__()
        assert entered.wait(5)
        _wait_for(lambda: client.spool.status.records == 2 or hold)
        with pytest.raises(CaptureIncomplete):
            client.close(0.3)
        never.set()
        client._exporter._thread.join(5)
        assert [gap["payload"]["expected_count"] for gap in _spooled_gaps(client.spool)] == [1]
        accepting = _Accepting()
        spool = Spool(SpoolConfig(directory=tmp_path / "spool"))
        assert spool.drain(accepting) == 1
        assert [e["type"] for e in _received(accepting)] == ["run.started"]
        assert spool.status.resolved == 1


class _OutageThenHold:
    """Refuses ``outage``, fails gap markers, holds ``hold`` until released; accepts the rest.

    A released ``hold`` fails unless ``hold_succeeds``.
    """

    def __init__(self, hold_succeeds: bool = False) -> None:
        import threading

        self.entered, self.release = threading.Event(), threading.Event()
        self.hold_succeeds = hold_succeeds

    def post(self, path, body, key, timeout):
        if path.endswith("/runs"):
            return Response(201, {}, json.dumps({"id": uuid7()}).encode())
        events = json.loads(body)["events"]
        if events[0]["type"] == "capture.gap":
            raise CaptureError("network down")
        contents = [item["payload"].get("content") for item in events]
        if "outage" in contents:
            return Response(503, {}, b"")
        if "hold" in contents:
            self.entered.set()
            self.release.wait(timeout)
            if not self.hold_succeeds:
                raise CaptureError("test transport timeout")
        return Response(200, {}, json.dumps({"accepted": len(events), "duplicates": 0}).encode())


class TestGapIsNeverResolvedOverALoss:
    """Issue #514 review: a drain must not resolve a gap while any event of its stream is lost."""

    @pytest.fixture(autouse=True)
    def _restore_run_context(self):
        # Some tests enter a run without exiting it; restore the context they leave set.
        from anvil._client import _CURRENT, _SCOPE

        current, scope = _CURRENT.set(None), _SCOPE.set(None)
        yield
        _SCOPE.reset(scope)
        _CURRENT.reset(current)

    def _client(self, directory: Path, transport) -> AnvilClient:
        return AnvilClient(project_id=uuid7(), transport=transport,
                           exporter=ExporterConfig(max_attempts=1, request_timeout=60.0,
                                                   max_retry_delay=0.05),
                           spool=SpoolConfig(directory=directory),
                           redaction=RedactionPolicy(allow=("/content",)))

    @staticmethod
    def _fail_to_spool(client: AnvilClient, content: str) -> None:
        original = client.spool.store

        def store(item, **options):
            if item["payload"].get("content") == content:
                raise OSError(28, "No space left on device")
            return original(item, **options)

        client.spool.store = store

    def _outage_then_close(self, tmp_path: Path, *, lose: str, finish: bool,
                           hold_succeeds: bool = False) -> Path:
        from anvil import CaptureIncomplete

        directory = tmp_path / "spool"
        transport = _OutageThenHold(hold_succeeds)
        client = self._client(directory, transport)
        run = client.run("agent", run_id=uuid7(), stream_id=uuid7()).__enter__()
        client.flush(5)
        run.message("user", "outage")
        # The event and then its gap marker fail, and both are spooled.
        _wait_for(lambda: client.spool.status.records == 2)
        run.message("user", "hold")
        assert transport.entered.wait(5)
        run.message("user", "lost-at-close" if lose == "queued" else "last")
        if finish:
            run.message("user", "after")
            run.__exit__(None, None, None)
        self._fail_to_spool(client, lose if lose != "queued" else "lost-at-close")
        with pytest.raises(CaptureIncomplete):
            client.close(0.3)
        transport.release.set()
        client._exporter._thread.join(5)
        assert not client._exporter._thread.is_alive()
        return directory

    def test_event_close_fails_to_spool_keeps_the_gap(self, tmp_path: Path) -> None:
        directory = self._outage_then_close(tmp_path, lose="queued", finish=True)
        spool = Spool(SpoolConfig(directory=directory))
        accepting = _Accepting()
        spool.drain(accepting)
        sent = _received(accepting)
        assert "lost-at-close" not in [e["payload"].get("content") for e in sent]
        assert "capture.gap" in [e["type"] for e in sent]
        assert spool.status.resolved == 0

    def test_last_event_of_a_stream_close_fails_to_spool_keeps_the_gap(
            self, tmp_path: Path) -> None:
        # Nothing follows the lost event, so no hole in the spooled sequences shows it.
        directory = self._outage_then_close(tmp_path, lose="last", finish=False,
                                            hold_succeeds=True)
        spool = Spool(SpoolConfig(directory=directory))
        accepting = _Accepting()
        spool.drain(accepting)
        sent = _received(accepting)
        assert [e["payload"].get("content") for e in sent if e["type"] == "message.created"] == [
            "outage", "hold"]
        assert [e["type"] for e in sent].count("capture.gap") == 1
        assert spool.status.resolved == 0

    def test_nothing_lost_at_close_still_resolves(self, tmp_path: Path) -> None:
        directory = self._outage_then_close(tmp_path, lose="nothing", finish=True)
        spool = Spool(SpoolConfig(directory=directory))
        accepting = _Accepting()
        spool.drain(accepting)
        sent = _received(accepting)
        assert [e["payload"].get("content") for e in sent if e["type"] == "message.created"] == [
            "outage", "hold", "last", "after"]
        assert "capture.gap" not in [e["type"] for e in sent]
        assert spool.status.resolved == 2

    def test_gap_stays_when_close_cannot_mark_it_resolvable(
            self, tmp_path: Path, monkeypatch) -> None:
        # A full disk may refuse the rewrite that makes a marker resolvable too.
        monkeypatch.setattr(Spool, "_rewrite", lambda *args: False)
        directory = self._outage_then_close(tmp_path, lose="nothing", finish=True)
        monkeypatch.undo()
        spool = Spool(SpoolConfig(directory=directory))
        accepting = _Accepting()
        spool.drain(accepting)
        assert "capture.gap" in [e["type"] for e in _received(accepting)]
        assert spool.status.resolved == 0

    def _resolvable(self, spool: Spool, after: int = 2):
        return TestDrainResolvesGaps()._outage(spool, after=after)

    def test_corrupt_record_of_the_stream_keeps_the_gap(self, spool) -> None:
        events, marker, later = self._resolvable(spool)
        [path] = [path for path, item in spool.recover()
                  if item["event_id"] == later[0]["event_id"]]
        path.write_bytes(b"{not json\n")
        # The first drain fails after dropping the corrupt record and
        # renumbering over it; the next must still send the gap.
        assert spool.drain(_Recording503()) == 0
        assert spool.status.corrupt == 1
        accepting = _Accepting()
        fresh = Spool(SpoolConfig(directory=spool.config.directory))
        fresh.drain(accepting)
        sent = _received(accepting)
        assert marker["event_id"] in [e["event_id"] for e in sent]
        assert fresh.status.resolved == 0

    def test_corrupt_last_record_of_the_stream_keeps_the_gap(self, spool) -> None:
        events, marker, later = self._resolvable(spool)
        [path] = [path for path, item in spool.recover()
                  if item["event_id"] == later[-1]["event_id"]]
        path.write_bytes(b"garbage\n")
        accepting = _Accepting()
        spool.drain(accepting)
        assert marker["event_id"] in [e["event_id"] for e in _received(accepting)]
        assert (spool.status.corrupt, spool.status.resolved) == (1, 0)

    @pytest.mark.parametrize("which", [0, -1], ids=["middle", "last"])
    def test_expired_record_of_the_stream_keeps_the_gap(self, spool, which) -> None:
        events, marker, later = self._resolvable(spool)
        [path] = [path for path, item in spool.recover()
                  if item["event_id"] == later[which]["event_id"]]
        old = time.time() - spool.config.max_age_seconds - 60
        os.utime(path, (old, old))
        # Another process expires it, as its own store() would, before the drain.
        assert Spool(SpoolConfig(directory=spool.config.directory)).expire() == 1
        accepting = _Accepting()
        fresh = Spool(SpoolConfig(directory=spool.config.directory))
        fresh.drain(accepting)
        assert marker["event_id"] in [e["event_id"] for e in _received(accepting)]
        assert fresh.status.resolved == 0

    def test_rejected_record_of_the_stream_keeps_the_gap_for_the_next_drain(
            self, spool) -> None:
        run, stream = uuid7(), uuid7()
        first = {**event(run, stream_id=stream), "sequence": 5}
        spool.store(first)
        stray = {**event(run, stream_id=stream), "sequence": 6}
        spool.store(stray)
        lost = {**event(run, stream_id=stream), "sequence": 7}
        spool.store(lost)
        marker = _marker(run, stream, 8, 1)
        spool.store(marker, resolves=[lost["event_id"]])

        class RejectsStrayThen503(_Accepting):
            def post(self, path, body, key, timeout):
                ids = [e["event_id"] for e in json.loads(body)["events"]]
                if stray["event_id"] in ids:
                    return Response(422, {}, b"")
                if lost["event_id"] in ids:
                    return Response(503, {}, b"")
                return super().post(path, body, key, timeout)

        spool.drain(RejectsStrayThen503(), project_id=uuid7(), max_batch=1)
        assert spool.status.rejected == 1
        accepting = _Accepting()
        fresh = Spool(SpoolConfig(directory=spool.config.directory))
        fresh.drain(accepting, project_id=uuid7())
        assert marker["event_id"] in [e["event_id"] for e in _received(accepting)]
        assert fresh.status.resolved == 0

    def test_edited_resolves_fails_safe(self, spool) -> None:
        # The marker counts two events, one of them never spooled; an edit
        # naming an earlier event of the stream must not make it resolvable.
        run, stream = uuid7(), uuid7()
        earlier, kept = ({**event(run, stream_id=stream), "sequence": 5} for _ in range(2))
        spool.store(earlier)
        spool.store(kept)
        marker = _marker(run, stream, 7, 2)
        spool.store(marker, resolves=[kept["event_id"]])
        [path] = [path for path, item in spool.recover() if item["event_id"] == marker["event_id"]]
        record = json.loads(path.read_bytes())
        record["resolves"] = sorted([earlier["event_id"], kept["event_id"]])
        path.write_bytes(json.dumps(record, separators=(",", ":")).encode() + b"\n")
        accepting = _Accepting()
        spool.drain(accepting)
        assert marker["event_id"] in [e["event_id"] for e in _received(accepting)]
        assert (spool.status.corrupt, spool.status.resolved) == (0, 0)


class TestALossAnywhereKeepsEveryGap:
    """Issue #514 re-review: a loss in any run or stream makes every spooled gap unresolvable.

    The drain renumbers a stream over a resolved gap, so a resolved gap in one
    stream hides nothing by itself; but the exporter cannot tell which gap
    would have shown an event it failed to spool, so it resolves none.
    """

    @pytest.fixture(autouse=True)
    def _restore_run_context(self):
        # The runs below are entered and exited in a with block, but a failed
        # assertion inside it must not leave another test a current run.
        from anvil._client import _CURRENT, _SCOPE

        current, scope = _CURRENT.set(None), _SCOPE.set(None)
        yield
        _SCOPE.reset(scope)
        _CURRENT.reset(current)

    def _close_two_streams(self, tmp_path: Path, *, same_run: bool, lose: str | None) -> Path:
        from anvil import CaptureIncomplete

        directory = tmp_path / "spool"
        transport = _OutageThenHold()
        client = TestGapIsNeverResolvedOverALoss()._client(directory, transport)
        run_a = uuid7()
        run_b = run_a if same_run else uuid7()
        with client.run("agent", run_id=run_a, stream_id=uuid7()) as one, \
                client.run("agent", run_id=run_b, stream_id=uuid7()) as two:
            client.flush(5)
            one.message("user", "outage")
            # The event and then its gap marker fail, and both are spooled.
            _wait_for(lambda: client.spool.status.records == 2)
            one.message("user", "hold")
            assert transport.entered.wait(5)
            for content in ("t-before", "t-lost", "t-after"):
                two.message("user", content)
        if lose is not None:
            TestGapIsNeverResolvedOverALoss._fail_to_spool(client, lose)
        with pytest.raises(CaptureIncomplete):
            client.close(0.3)
        transport.release.set()
        client._exporter._thread.join(5)
        assert not client._exporter._thread.is_alive()
        return directory

    @pytest.mark.parametrize("same_run", [True, False], ids=["other_stream", "other_run"])
    def test_event_another_stream_lost_at_close_keeps_the_outage_gap(
            self, tmp_path: Path, same_run: bool) -> None:
        directory = self._close_two_streams(tmp_path, same_run=same_run, lose="t-lost")
        spool = Spool(SpoolConfig(directory=directory))
        accepting = _Accepting()
        spool.drain(accepting)
        sent = _received(accepting)
        contents = [e["payload"].get("content") for e in sent]
        assert "t-lost" not in contents
        assert {"outage", "hold", "t-before", "t-after"} <= set(contents)
        gaps = [e for e in sent if e["type"] == "capture.gap"]
        assert gaps and all(gap["payload"]["reason"] == "exporter_failure" for gap in gaps)
        assert spool.status.resolved == 0

    @pytest.mark.parametrize("same_run", [True, False], ids=["other_stream", "other_run"])
    def test_nothing_lost_at_close_still_resolves_across_streams(
            self, tmp_path: Path, same_run: bool) -> None:
        directory = self._close_two_streams(tmp_path, same_run=same_run, lose=None)
        spool = Spool(SpoolConfig(directory=directory))
        accepting = _Accepting()
        spool.drain(accepting)
        sent = _received(accepting)
        assert "capture.gap" not in [e["type"] for e in sent]
        assert spool.status.resolved == 2

    def test_rejected_batch_of_another_stream_keeps_the_gap(self, spool) -> None:
        # The server holds none of a rejected batch, so the drain resolves no
        # gap after it, in any stream, as it does for a corrupt record.
        other_run, other_stream = uuid7(), uuid7()
        spool.store({**event(other_run, stream_id=other_stream), "sequence": 3})
        events, marker, later = TestDrainResolvesGaps()._outage(spool)
        accepting = _RejectsFirst()
        spool.drain(accepting, project_id=uuid7())
        assert marker["event_id"] in [e["event_id"] for e in _received(accepting)]
        assert (spool.status.rejected, spool.status.resolved) == (1, 0)
