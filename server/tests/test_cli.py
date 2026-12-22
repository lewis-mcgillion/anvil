"""Behaviour of the ``anvil playback`` CLI, including its failure paths.

The CLI is the operator-facing half of ANVIL-035. These tests assert the same
invariant the REST tests assert — playback executes nothing — and additionally
pin the exit codes, because CI pipelines branch on them.
"""

from __future__ import annotations

import contextlib
import email.message
import io
import itertools
import json
import pathlib
import socket
import threading
import urllib.error
import urllib.request

import pytest

from anvil_server import cli
from anvil_server.cli import (
    EXIT_API,
    EXIT_UNPROJECTABLE,
    EXIT_USAGE,
    main,
)

CORPUS = pathlib.Path(__file__).resolve().parents[2] / "fixtures" / "conformance" / "v1"
GOLDEN = json.loads((CORPUS / "projections.json").read_text())


def golden_for(fixture_id: str) -> dict:
    return next(
        entry for entry in GOLDEN["projections"] if entry["id"] == fixture_id
    )


def run(capsys, *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


class TestProjection:
    def test_projects_a_recording_to_its_published_hash(self, capsys):
        code, out, _ = run(
            capsys, "playback", "projection", "--recording", str(CORPUS / "retries.json")
        )
        assert code == 0
        payload = json.loads(out)
        assert payload["projection_hash"] == golden_for("retries")["projection_hash"]
        assert payload["event_count"] == golden_for("retries")["event_count"]

    def test_declares_that_it_executed_nothing(self, capsys):
        _, out, _ = run(
            capsys, "playback", "projection", "--recording", str(CORPUS / "errors.json")
        )
        payload = json.loads(out)
        assert payload["mode"] == "recorded_playback"
        assert payload["executes_agent_code"] is False
        assert payload["executes_tools"] is False
        assert payload["contacts_model_provider"] is False
        assert payload["schedules_jobs"] is False

    def test_output_is_deterministic_across_invocations(self, capsys):
        first = run(
            capsys, "playback", "projection", "--recording", str(CORPUS / "errors.json")
        )[1]
        second = run(
            capsys, "playback", "projection", "--recording", str(CORPUS / "errors.json")
        )[1]
        assert first == second

    def test_cursor_seeks_to_an_earlier_position(self, capsys):
        full = json.loads(
            run(
                capsys,
                "playback",
                "projection",
                "--recording",
                str(CORPUS / "retries.json"),
            )[1]
        )
        cursor_at_two = golden_for("retries")
        code, out, _ = run(
            capsys,
            "playback",
            "projection",
            "--recording",
            str(CORPUS / "retries.json"),
            "--cursor",
            json.loads(
                (CORPUS / "retries.json").read_text()
            )["events"][1]["event_id"],
        )
        assert code == 0
        seeked = json.loads(out)
        assert seeked["position"] < full["position"]
        assert (
            seeked["projection_hash"]
            == cursor_at_two["position_hashes"][seeked["position"]]
        )

    def test_unknown_cursor_is_a_usage_error(self, capsys):
        code, _, err = run(
            capsys,
            "playback",
            "projection",
            "--recording",
            str(CORPUS / "retries.json"),
            "--cursor",
            "00000000-0000-7000-8000-00000000ffff",
        )
        assert code == EXIT_USAGE
        assert "Cursor does not identify" in err

    def test_unsupported_projection_version_is_refused(self, capsys):
        code, _, err = run(
            capsys,
            "playback",
            "projection",
            "--recording",
            str(CORPUS / "errors.json"),
            "--projection-version",
            "99",
        )
        assert code == EXIT_USAGE
        assert "not supported" in err


class TestRejections:
    def test_a_capture_gap_cannot_be_projected(self, capsys):
        code, _, err = run(
            capsys,
            "playback",
            "projection",
            "--recording",
            str(CORPUS / "missing-events.json"),
        )
        assert code == EXIT_UNPROJECTABLE
        assert "cannot be projected" in err

    def test_missing_file_reports_a_usage_error(self, capsys, tmp_path):
        code, _, err = run(
            capsys, "playback", "projection", "--recording", str(tmp_path / "nope.json")
        )
        assert code == EXIT_USAGE
        assert "Cannot read" in err

    def test_invalid_json_reports_a_usage_error(self, capsys, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("{not json")
        code, _, err = run(capsys, "playback", "projection", "--recording", str(bad))
        assert code == EXIT_USAGE
        assert "not valid JSON" in err

    def test_a_json_array_is_rejected(self, capsys, tmp_path):
        bad = tmp_path / "array.json"
        bad.write_text("[]")
        code, _, err = run(capsys, "playback", "projection", "--recording", str(bad))
        assert code == EXIT_USAGE
        assert "must contain a JSON object" in err

    def test_a_document_without_events_is_rejected(self, capsys, tmp_path):
        bad = tmp_path / "empty.json"
        bad.write_text(json.dumps({"run": {"run_id": "r"}}))
        code, _, err = run(capsys, "playback", "projection", "--recording", str(bad))
        assert code == EXIT_USAGE
        assert "no 'events' array" in err

    def test_a_non_object_event_is_rejected(self, capsys, tmp_path):
        bad = tmp_path / "events.json"
        bad.write_text(json.dumps({"events": ["nope"]}))
        code, _, err = run(capsys, "playback", "projection", "--recording", str(bad))
        assert code == EXIT_USAGE
        assert "non-object event" in err

    def test_no_source_is_rejected(self, capsys):
        code, _, err = run(capsys, "playback", "projection")
        assert code == EXIT_USAGE
        assert "--recording" in err

    def test_two_sources_are_rejected(self, capsys):
        code, _, err = run(
            capsys,
            "playback",
            "projection",
            "--recording",
            str(CORPUS / "errors.json"),
            "--api",
            "https://example.invalid",
        )
        assert code == EXIT_USAGE
        assert "not both" in err

    def test_api_requires_project_and_run(self, capsys):
        code, _, err = run(
            capsys, "playback", "projection", "--api", "https://example.invalid"
        )
        assert code == EXIT_USAGE
        assert "--project" in err

    def test_api_rejects_a_non_http_scheme(self, capsys):
        code, _, err = run(
            capsys,
            "playback",
            "projection",
            "--api",
            "file:///etc/passwd",
            "--project",
            "p",
            "--run",
            "r",
        )
        assert code == EXIT_USAGE
        assert "http or https" in err


class TestStreams:
    def test_reconstructs_the_recorded_text(self, capsys):
        code, out, _ = run(
            capsys, "playback", "streams", "--recording", str(CORPUS / "streaming.json")
        )
        assert code == 0
        payload = json.loads(out)
        assert [record["text"] for record in payload["streams"]] == ["hello"]
        assert payload["executes_tools"] is False

    def test_transcript_prints_plain_text(self, capsys):
        code, out, _ = run(
            capsys,
            "playback",
            "streams",
            "--recording",
            str(CORPUS / "streaming.json"),
            "--transcript",
        )
        assert code == 0
        assert out == "hello\n"

    def test_a_missing_chunk_index_is_reported_not_presented_as_complete(self, capsys, tmp_path):
        stream, invocation = "00000000-0000-7000-8000-000000000002", "00000000-0000-7000-8000-000000000020"

        def chunk(number, index, text, parents=()):
            return {"event_id": f"00000000-0000-7000-8000-00000000001{number}", "stream_id": stream,
                    "sequence": number, "type": "model.chunk", "parent_event_ids": list(parents),
                    "invocation_id": invocation, "payload": {"chunk_index": index, "chunk": text}}

        first, second = chunk(0, 0, "Hel"), chunk(1, 2, "world", ("00000000-0000-7000-8000-000000000010",))
        done = {"event_id": "00000000-0000-7000-8000-000000000012", "stream_id": stream, "sequence": 2,
                "type": "model.completed", "parent_event_ids": [second["event_id"]],
                "invocation_id": invocation, "payload": {}}
        recording = tmp_path / "gap.json"
        recording.write_text(json.dumps({"run": {"run_id": "00000000-0000-7000-8000-000000000001"},
                                         "events": [first, second, done]}))
        code, out, _ = run(capsys, "playback", "streams", "--recording", str(recording))
        assert code == 0
        [record] = json.loads(out)["streams"]
        assert record["truncated"] is True
        assert record["chunk_gaps"] == [{"chunk_index": 1, "problem": "missing"}]

    def test_a_non_string_chunk_fails_closed(self, capsys, tmp_path):
        bad = tmp_path / "chunk.json"
        bad.write_text(
            json.dumps(
                {
                    "run": {"run_id": "00000000-0000-7000-8000-000000000001"},
                    "events": [
                        {
                            "event_id": "00000000-0000-7000-8000-000000000010",
                            "stream_id": "00000000-0000-7000-8000-000000000002",
                            "sequence": 1,
                            "type": "model.chunk",
                            "parent_event_ids": [],
                            "invocation_id": "00000000-0000-7000-8000-000000000020",
                            "payload": {"chunk_index": 0, "chunk": 5},
                        }
                    ],
                }
            )
        )
        code, _, err = run(capsys, "playback", "streams", "--recording", str(bad))
        assert code == EXIT_UNPROJECTABLE
        assert "cannot be reconstructed" in err


class TestPlay:
    @pytest.mark.parametrize("speed", ["0", "1", "4"])
    def test_frames_are_identical_regardless_of_speed(self, capsys, speed):
        code, out, _ = run(
            capsys,
            "playback",
            "play",
            "--recording",
            str(CORPUS / "streaming.json"),
            "--speed",
            speed,
        )
        assert code == 0
        assert out == "hello\n"

    def test_play_never_sleeps_in_real_time(self, capsys, monkeypatch):
        """A simulated clock keeps the command safe to run in CI."""
        import time

        def explode(_seconds):  # pragma: no cover - must never run
            raise AssertionError("playback slept against the wall clock")

        monkeypatch.setattr(time, "sleep", explode)
        code, out, _ = run(
            capsys, "playback", "play", "--recording", str(CORPUS / "streaming.json")
        )
        assert code == 0
        assert out == "hello\n"


class TestVerify:
    def test_matching_hash_succeeds(self, capsys):
        code, out, _ = run(
            capsys,
            "playback",
            "verify",
            "--recording",
            str(CORPUS / "retries.json"),
            "--expect",
            golden_for("retries")["projection_hash"],
        )
        assert code == 0
        assert json.loads(out)["matched"] is True

    def test_drifted_hash_fails_and_reports_both_values(self, capsys):
        expected = "0" * 64
        code, out, err = run(
            capsys,
            "playback",
            "verify",
            "--recording",
            str(CORPUS / "retries.json"),
            "--expect",
            expected,
        )
        assert code == EXIT_UNPROJECTABLE
        payload = json.loads(out)
        assert payload["matched"] is False
        assert payload["expected_hash"] == expected
        assert payload["projection_hash"] == golden_for("retries")["projection_hash"]
        assert expected in err

    def test_without_expect_it_reports_the_hash(self, capsys):
        code, out, _ = run(
            capsys, "playback", "verify", "--recording", str(CORPUS / "errors.json")
        )
        assert code == 0
        payload = json.loads(out)
        assert payload["matched"] is True
        assert payload["expected_hash"] is None


class TestApiSource:
    def test_network_failure_is_reported_as_an_api_error(self, capsys, monkeypatch):
        import urllib.error

        def explode(*_args, **_kwargs):
            raise urllib.error.URLError("connection refused")

        monkeypatch.setattr(cli, "_open", explode)
        code, _, err = run(
            capsys,
            "playback",
            "projection",
            "--api",
            "https://anvil.invalid",
            "--project",
            "p",
            "--run",
            "r",
        )
        assert code == EXIT_API
        assert "Cannot reach" in err

    def test_http_error_is_reported_with_its_status(self, capsys, monkeypatch):
        import io
        import urllib.error

        def explode(*_args, **_kwargs):
            raise urllib.error.HTTPError(
                "https://anvil.invalid", 403, "Forbidden", {}, io.BytesIO(b"denied")
            )

        monkeypatch.setattr(cli, "_open", explode)
        code, _, err = run(
            capsys,
            "playback",
            "projection",
            "--api",
            "https://anvil.invalid",
            "--project",
            "p",
            "--run",
            "r",
        )
        assert code == EXIT_API
        assert "403" in err

    def test_the_api_source_only_issues_a_get(self, capsys, monkeypatch):
        seen = {}

        class Response:
            def read(self):
                return json.dumps(
                    json.loads((CORPUS / "errors.json").read_text())
                ).encode()

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        def capture(request, timeout=None):
            seen["method"] = request.get_method()
            seen["url"] = request.full_url
            seen["auth"] = request.get_header("Authorization")
            return Response()

        monkeypatch.setattr(cli, "_open", capture)
        code, _, _ = run(
            capsys,
            "playback",
            "projection",
            "--api",
            "https://anvil.invalid",
            "--project",
            "p1",
            "--run",
            "r1",
            "--token",
            "secret",
        )
        assert code == 0
        assert seen["method"] == "GET"
        assert seen["url"].startswith(
            "https://anvil.invalid/v1/projects/p1/runs/r1/events"
        )
        assert seen["auth"] == "Bearer secret"

    def test_token_falls_back_to_the_environment(self, capsys, monkeypatch):
        seen = {}

        class Response:
            def read(self):
                return (CORPUS / "errors.json").read_text().encode()

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        def capture(request, timeout=None):
            seen["auth"] = request.get_header("Authorization")
            return Response()

        monkeypatch.setenv("ANVIL_TOKEN", "from-env")
        monkeypatch.setattr(cli, "_open", capture)
        code, _, _ = run(
            capsys,
            "playback",
            "projection",
            "--api",
            "https://anvil.invalid",
            "--project",
            "p",
            "--run",
            "r",
        )
        assert code == 0
        assert seen["auth"] == "Bearer from-env"

    def test_a_token_is_never_written_to_output(self, capsys, monkeypatch):
        class Response:
            def read(self):
                return (CORPUS / "errors.json").read_text().encode()

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        monkeypatch.setattr(
            cli, "_open", lambda *a, **k: Response()
        )
        code, out, err = run(
            capsys,
            "playback",
            "projection",
            "--api",
            "https://anvil.invalid",
            "--project",
            "p",
            "--run",
            "r",
            "--token",
            "super-secret-token",
        )
        assert code == 0
        assert "super-secret-token" not in out
        assert "super-secret-token" not in err


class TestNoExecution:
    """Playback must not reach the job queue or a model provider."""

    def test_cli_imports_no_execution_machinery(self):
        source = pathlib.Path(cli.__file__).read_text()
        for forbidden in (
            "from .jobs import",
            "from .worker import",
            "from .capture import",
            "JobQueue",
            "broker",
        ):
            assert forbidden not in source

    def test_job_queue_is_never_constructed(self, capsys, monkeypatch):
        import anvil_server.jobs as jobs

        for name in dir(jobs):
            attribute = getattr(jobs, name)
            if isinstance(attribute, type) and name.endswith("Queue"):
                monkeypatch.setattr(
                    attribute,
                    "__init__",
                    lambda *a, **k: (_ for _ in ()).throw(
                        AssertionError("playback constructed a job queue")
                    ),
                )
        code, _, _ = run(
            capsys, "playback", "projection", "--recording", str(CORPUS / "errors.json")
        )
        assert code == 0

    def test_playback_opens_no_database_connection(self, capsys, monkeypatch):
        import anvil_server.database as database

        monkeypatch.setattr(
            database,
            "engine_for",
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("playback opened a database engine")
            ),
        )
        code, _, _ = run(
            capsys, "playback", "streams", "--recording", str(CORPUS / "streaming.json")
        )
        assert code == 0


class TestHelp:
    def test_bare_invocation_shows_help_without_failing_hard(self, capsys):
        code, _, _ = run(capsys)
        assert code in {0, EXIT_USAGE}

    def test_playback_help_states_the_read_only_guarantee(self, capsys):
        code, out, _ = run(capsys, "playback", "--help")
        assert code == 0
        assert "read-only" in out.lower()


class TestClickCompatibility:
    """Typer vendors Click, but a standalone Click is often installed too.

    The two define distinct classes with identical names. Catching only one
    lets the other escape as an unhandled traceback, which is how bare
    ``anvil`` once crashed instead of printing help.
    """

    def test_exception_tuple_covers_every_installed_click(self):
        modules = cli._click_modules()
        assert modules, "no Click implementation was found"
        caught = cli.click_exceptions()
        for module in modules:
            namespace = getattr(module, "exceptions", module)
            usage = getattr(namespace, "UsageError", None) or getattr(
                module, "UsageError", None
            )
            assert usage in caught

    def test_vendored_typer_click_is_preferred_first(self):
        modules = cli._click_modules()
        assert modules[0].__name__.startswith("typer")

    def test_bare_invocation_never_raises(self, capsys):
        # Regression: this used to escape main() as a traceback.
        code = cli.main([])
        capsys.readouterr()
        assert code == EXIT_USAGE


class TestApiPagination:
    """The list-events endpoint pages; projecting one page would truncate."""

    def _serve(self, monkeypatch, pages):
        calls = []

        class Response:
            def __init__(self, body):
                self._body = body

            def read(self):
                return json.dumps(self._body).encode()

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        def fake(request, timeout=None):
            calls.append(request.full_url)
            return Response(pages[len(calls) - 1])

        monkeypatch.setattr(cli, "_open", fake)
        return calls

    def test_every_page_is_followed(self, capsys, monkeypatch):
        recording = json.loads((CORPUS / "retries.json").read_text())
        events = recording["events"]
        pages = [
            {"items": events[:2], "next_cursor": "c1"},
            {"items": events[2:4], "next_cursor": "c2"},
            {"items": events[4:], "next_cursor": None},
        ]
        calls = self._serve(monkeypatch, pages)
        code, out, _ = run(
            capsys,
            "playback",
            "projection",
            "--api",
            "https://anvil.invalid",
            "--project",
            "p",
            "--run",
            recording["run"]["run_id"],
        )
        assert code == 0
        assert len(calls) == 3
        payload = json.loads(out)
        # The whole recording must be projected, matching the published golden.
        assert payload["event_count"] == golden_for("retries")["event_count"]
        assert payload["projection_hash"] == golden_for("retries")["projection_hash"]

    def test_a_single_page_still_works(self, capsys, monkeypatch):
        recording = json.loads((CORPUS / "errors.json").read_text())
        calls = self._serve(
            monkeypatch, [{"items": recording["events"], "next_cursor": None}]
        )
        code, out, _ = run(
            capsys,
            "playback",
            "projection",
            "--api",
            "https://anvil.invalid",
            "--project",
            "p",
            "--run",
            recording["run"]["run_id"],
        )
        assert code == 0
        assert len(calls) == 1
        assert json.loads(out)["projection_hash"] == golden_for("errors")[
            "projection_hash"
        ]

    def test_a_repeated_cursor_fails_instead_of_looping(self, capsys, monkeypatch):
        recording = json.loads((CORPUS / "errors.json").read_text())
        page = {"items": recording["events"], "next_cursor": "same"}
        self._serve(monkeypatch, [page, page, page])
        code, _, err = run(
            capsys,
            "playback",
            "projection",
            "--api",
            "https://anvil.invalid",
            "--project",
            "p",
            "--run",
            "r",
        )
        assert code == EXIT_API
        assert "repeated or invalid pagination cursor" in err

    def test_the_first_request_sends_no_cursor(self, capsys, monkeypatch):
        recording = json.loads((CORPUS / "errors.json").read_text())
        calls = self._serve(
            monkeypatch, [{"items": recording["events"], "next_cursor": None}]
        )
        run(
            capsys,
            "playback",
            "projection",
            "--api",
            "https://anvil.invalid",
            "--project",
            "p",
            "--run",
            "r",
        )
        assert "cursor=" not in calls[0]
        assert f"limit={cli.PAGE_SIZE}" in calls[0]


class TestMalformedInput:
    """Bad input is one ``error:`` line and a documented exit code, never a traceback."""

    @staticmethod
    def recording(tmp_path, **changes):
        document = json.loads((CORPUS / "retries.json").read_text())
        event = document["events"][1]
        for field, value in changes.items():
            if value is ...:
                del event[field]
            else:
                event[field] = value
        path = tmp_path / "recording.json"
        path.write_text(json.dumps(document))
        return path, event.get("event_id")

    @staticmethod
    def single_error_line(err):
        assert "Traceback" not in err
        assert err.count("\n") == 1 and err.startswith("error: "), err

    @pytest.mark.parametrize("command", ["projection", "streams", "verify", "play"])
    @pytest.mark.parametrize(
        ("field", "value", "problem"),
        [
            ("type", ..., "has no type"),
            ("type", 7, "has no type"),
            ("event_id", ..., "has no event_id"),
            ("stream_id", ..., "has no stream_id"),
            ("sequence", ..., "has no integer sequence"),
            ("sequence", "1", "has no integer sequence"),
            ("sequence", True, "has no integer sequence"),
            ("payload", ["x"], "has a payload that is not an object"),
            ("parent_event_ids", "e0", "has parent_event_ids that is not an array"),
        ],
    )
    def test_a_malformed_event_is_unprojectable(self, capsys, tmp_path, command, field, value, problem):
        path, event_id = self.recording(tmp_path, **{field: value})
        code, _, err = run(capsys, "playback", command, "--recording", str(path))
        assert code == EXIT_UNPROJECTABLE
        self.single_error_line(err)
        position = "event 2" if field == "event_id" else f"event {event_id}"
        assert f"Recording cannot be projected: {position} {problem}" in err

    def test_a_null_payload_and_absent_parents_are_accepted(self, capsys, tmp_path):
        path, _ = self.recording(tmp_path, payload=None, parent_event_ids=...)
        code, _, err = run(capsys, "playback", "projection", "--recording", str(path))
        assert (code, err) == (0, "")

    def test_a_file_that_is_not_utf8_is_a_usage_error(self, capsys, tmp_path):
        path = tmp_path / "binary.json"
        path.write_bytes(b"\xff\xfe\x00{")
        code, _, err = run(capsys, "playback", "projection", "--recording", str(path))
        assert code == EXIT_USAGE
        self.single_error_line(err)
        assert f"error: {path} is not UTF-8 text" in err

    @pytest.mark.parametrize("speed", ["5000", "1000.5", "0.001"])
    def test_an_out_of_range_speed_is_a_usage_error(self, capsys, speed):
        code, out, err = run(capsys, "playback", "play", "--recording",
                             str(CORPUS / "streaming.json"), "--speed", speed)
        assert code == EXIT_USAGE
        assert out == ""
        self.single_error_line(err)
        assert "--speed must be 0 or between 0.01 and 1000" in err

    @pytest.mark.parametrize("speed", ["0", "0.01", "1000"])
    def test_the_speed_bounds_are_accepted(self, capsys, speed):
        code, out, err = run(capsys, "playback", "play", "--recording",
                             str(CORPUS / "streaming.json"), "--speed", speed)
        assert (code, out, err) == (0, "hello\n", "")

    @pytest.mark.parametrize(("command", "exit_code"), [
        (("playback", "projection", "--run", "r"), EXIT_USAGE),
        (("test", "run", "suite.yaml"), cli.EXIT_INVALID),
    ])
    def test_an_unparseable_api_url_is_a_usage_error(self, capsys, command, exit_code):
        code, _, err = run(capsys, *command, "--api", "http://[::1", "--project", "p")
        assert code == exit_code
        self.single_error_line(err)
        assert "--api must be an http or https URL" in err

    def test_verify_accepts_a_sha256_prefixed_hash(self, capsys):
        expected = "sha256:" + golden_for("retries")["projection_hash"]
        code, out, err = run(capsys, "playback", "verify", "--recording",
                             str(CORPUS / "retries.json"), "--expect", expected)
        assert (code, err) == (0, "")
        payload = json.loads(out)
        assert payload["matched"] is True
        assert payload["expected_hash"] == expected

    def test_a_prefixed_drifted_hash_still_fails(self, capsys):
        code, out, _ = run(capsys, "playback", "verify", "--recording",
                           str(CORPUS / "retries.json"), "--expect", "sha256:" + "0" * 64)
        assert code == EXIT_UNPROJECTABLE
        assert json.loads(out)["matched"] is False


def test_a_recording_with_an_uncanonical_integer_fails_closed(capsys, tmp_path):
    recording = json.loads((CORPUS / "parallel-calls.json").read_text())
    requested = next(e for e in recording["events"] if e["type"] == "tool.requested")
    requested["payload"]["arguments"] = {"user_id": 1152921504606846976}
    path = tmp_path / "big-integer.json"
    path.write_text(json.dumps(recording))
    for command in ("projection", "verify"):
        code, out, err = run(capsys, "playback", command, "--recording", str(path))
        assert code == EXIT_UNPROJECTABLE
        assert out == ""
        assert err.count("\n") == 1 and err.startswith("error:")
        assert "integer" in err and "Traceback" not in err


def test_hash_refuses_an_uncanonical_projection_with_the_generic_reason():
    from anvil_server.canonical import NO_CANONICAL_FORM

    with pytest.raises(cli.CliError) as raised:
        cli._hash({"user_id": 1152921504606846976})
    assert raised.value.code == EXIT_UNPROJECTABLE
    assert str(raised.value) == "Recording cannot be projected: " + NO_CANONICAL_FORM
    assert cli._hash({"user_id": 1}) == cli.projection_hash({"user_id": 1})


class TestProjectionVersion2:
    """#279: version 2 sees payload changes that version 1 hashes the same."""

    @staticmethod
    def _recording(tmp_path, name, content):
        events = [
            {"event_id": "01900000-0000-7000-8000-0000000000e0", "run_id": "01900000-0000-7000-8000-0000000000r1",
             "stream_id": "01900000-0000-7000-8000-0000000000s1", "sequence": 0, "type": "run.started",
             "occurred_at": "2026-01-01T00:00:00Z", "parent_event_ids": [], "invocation_id": None,
             "payload": {}},
            {"event_id": "01900000-0000-7000-8000-0000000000e1", "run_id": "01900000-0000-7000-8000-0000000000r1",
             "stream_id": "01900000-0000-7000-8000-0000000000s1", "sequence": 1, "type": "message.created",
             "occurred_at": "2026-01-01T00:00:00Z", "parent_event_ids": [], "invocation_id": None,
             "payload": {"role": "user", "content": content, "redactions": [], "replay_safe": True}},
        ]
        path = tmp_path / name
        path.write_text(json.dumps({"events": events}))
        return str(path)

    def _hash(self, capsys, recording, version):
        code, out, _ = run(capsys, "playback", "projection", "--recording", recording,
                           "--projection-version", version)
        assert code == 0
        return json.loads(out)

    def test_version_2_detects_a_changed_message(self, capsys, tmp_path):
        a = self._recording(tmp_path, "a.json", "transfer $99")
        b = self._recording(tmp_path, "b.json", "transfer $10")
        expected = self._hash(capsys, a, "2")["projection_hash"]
        code, out, _ = run(capsys, "playback", "verify", "-r", b, "--projection-version", "2",
                           "--expect", expected)
        assert code == 2
        assert json.loads(out)["matched"] is False

    def test_version_1_is_unchanged(self, capsys, tmp_path):
        a = self._recording(tmp_path, "a.json", "transfer $99")
        b = self._recording(tmp_path, "b.json", "transfer $10")
        expected = self._hash(capsys, a, "1")["projection_hash"]
        code, out, _ = run(capsys, "playback", "verify", "-r", b, "--projection-version", "1",
                           "--expect", expected)
        assert code == 0
        assert json.loads(out)["matched"] is True

    def test_version_2_projects_message_content(self, capsys, tmp_path):
        payload = self._hash(capsys, self._recording(tmp_path, "a.json", "hi"), "2")
        assert payload["projection"]["messages"][0]["role"] == "user"
        assert payload["projection"]["messages"][0]["content"] == "hi"

    def test_version_3_is_refused(self, capsys, tmp_path):
        code, _, err = run(capsys, "playback", "verify", "-r",
                           self._recording(tmp_path, "a.json", "hi"),
                           "--projection-version", "3")
        assert code != 0
        assert "not supported" in err


def _long_stream_recording(tmp_path, chunks=10_000):
    recording = json.loads((CORPUS / "streaming.json").read_text())
    template = next(e for e in recording["events"] if e["type"] == "model.chunk")
    others = [e for e in recording["events"] if e["type"] != "model.chunk"]
    started = next(e for e in others if e["type"] == "run.started")
    rest = [e for e in others if e is not started]
    events, previous = [started], started["event_id"]
    for index in range(chunks):
        identifier = f"00000000-0000-7000-8001-{index:012d}"
        events.append({**template, "event_id": identifier, "parent_event_ids": [previous],
                       "payload": {"chunk": "abcdef", "chunk_index": index}})
        previous = identifier
    for extra in rest:
        events.append({**extra, "parent_event_ids": [previous]})
        previous = extra["event_id"]
    for sequence, item in enumerate(events, start=1):
        item["sequence"] = sequence
    recording["events"] = events
    path = tmp_path / "long.json"
    path.write_text(json.dumps(recording))
    return path


def test_streams_output_for_a_long_stream_stays_linear(capsys, tmp_path):
    path = _long_stream_recording(tmp_path)
    code, out, err = run(capsys, "playback", "streams", "--recording", str(path))
    assert code == 0, err
    assert len(out) < 5_000_000
    code, out, _ = run(capsys, "playback", "streams", "--recording", str(path), "--transcript")
    assert code == 0
    assert out.startswith("abcdef" * 10_000)



def _read_request(connection) -> bytes:
    """Read one whole request: the headers, then Content-Length bytes of body.

    Closing with part of a request unread makes the kernel reset the
    connection, and Windows then drops a reply the client has not read yet.
    """
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = connection.recv(65536)
        if not chunk:
            return data
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value.strip())
    while len(body) < length:
        chunk = connection.recv(65536)
        if not chunk:
            break
        body += chunk
    return head + b"\r\n\r\n" + body


def test_the_lost_response_server_reads_a_whole_post_before_replying():
    # http.client sends a POST's headers and body separately; a server that
    # stopped after the first recv would close with the body unread.
    left, right = socket.socketpair()
    with left, right:
        body = b"x" * 70_000
        sender = threading.Thread(target=lambda: (
            left.sendall(b"POST /v1/x HTTP/1.1\r\nHost: h\r\nContent-Length: 70000\r\n\r\n"),
            left.sendall(body)))
        sender.start()
        request = _read_request(right)
        sender.join()
    assert request.endswith(b"\r\n\r\n" + body)


@contextlib.contextmanager
def _serve(*replies: bytes):
    """Yield the URL of a server that reads each request, sends a reply and closes.

    The nth request gets the nth reply; requests past the end get the last one.
    """
    listener = socket.create_server(("127.0.0.1", 0))

    def loop():
        for count in itertools.count():
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            with connection:
                _read_request(connection)
                connection.sendall(replies[min(count, len(replies) - 1)])

    threading.Thread(target=loop, daemon=True).start()
    try:
        yield "http://127.0.0.1:%d" % listener.getsockname()[1]
    finally:
        # Linux keeps a listener that a thread is blocked accepting on open
        # until it is shut down; macOS and Windows refuse to shut down a
        # socket that is not connected, and close it on close() alone.
        with contextlib.suppress(OSError):
            listener.shutdown(socket.SHUT_RDWR)
        listener.close()


TRUNCATED = (
    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
    b"Content-Length: 100\r\n\r\n{\"items\":"
)
# An error status whose body is cut short, by Content-Length and by chunking.
TRUNCATED_500 = (
    b"HTTP/1.1 500 Internal Server Error\r\nContent-Type: application/json\r\n"
    b"Content-Length: 100\r\n\r\n{\"detail\":"
)
TRUNCATED_400 = TRUNCATED_500.replace(b"500 Internal Server Error", b"400 Bad Request")
TRUNCATED_503_CHUNKED = (
    b"HTTP/1.1 503 Service Unavailable\r\nTransfer-Encoding: chunked\r\n\r\n"
    b"5\r\nhello\r\n"
)


def _created(body: bytes, extra: bytes = b"") -> bytes:
    return (
        b"HTTP/1.1 201 Created\r\nContent-Type: application/json\r\n"
        b"Content-Length: %d\r\n" % len(body) + extra + b"\r\n" + body
    )


# Suite, version and suite run are created; the first poll is then dropped.
DROPPED_POLL = (
    _created(b'{"id": "s1"}'),
    _created(b'{"id": "v1"}'),
    _created(b"{}", b"Location: /v1/projects/p/suite-runs/r1\r\n"),
    b"",
)
SUITE = pathlib.Path(__file__).resolve().parents[2] / "fixtures" / "suites" / "baseline.yaml"
PROJECT = "0199b167-0000-7000-8000-000000000011"


@pytest.mark.parametrize(
    "reply, argv",
    [
        pytest.param(b"", ("playback", "projection", "--project", "p", "--run", "r"), id="playback-dropped"),
        pytest.param(TRUNCATED, ("playback", "verify", "--project", "p", "--run", "r"), id="playback-truncated"),
        pytest.param(b"", ("test", "run", str(SUITE), "--project", PROJECT), id="test-run-dropped"),
        pytest.param(TRUNCATED, ("test", "run", str(SUITE), "--project", PROJECT), id="test-run-truncated"),
        pytest.param(TRUNCATED_500, ("playback", "projection", "--project", "p", "--run", "r"),
                     id="playback-truncated-error"),
        pytest.param(TRUNCATED_503_CHUNKED, ("playback", "projection", "--project", "p", "--run", "r"),
                     id="playback-truncated-chunked-error"),
        pytest.param(TRUNCATED_500, ("test", "run", str(SUITE), "--project", PROJECT),
                     id="test-run-truncated-error"),
        # 400 on the first POST is the suite's fault; a cut body must not hide that it was cut.
        pytest.param(TRUNCATED_400, ("test", "run", str(SUITE), "--project", PROJECT),
                     id="test-run-truncated-invalid"),
        pytest.param(TRUNCATED_503_CHUNKED, ("test", "run", str(SUITE), "--project", PROJECT),
                     id="test-run-truncated-chunked-error"),
        pytest.param(DROPPED_POLL, ("test", "run", str(SUITE), "--project", PROJECT,
                                    "--poll-interval", "0.05"), id="test-run-dropped-poll"),
    ],
)
def test_a_lost_response_is_one_api_error_line(capsys, reply, argv):
    replies = reply if isinstance(reply, tuple) else (reply,)
    with _serve(*replies) as api:
        code, _, err = run(capsys, *argv, "--api", api)
    assert code == EXIT_API
    assert err.splitlines()[-1].startswith("error: ")
    assert "Traceback" not in err
    if argv[0] == "playback":
        assert len(err.splitlines()) == 1
    if reply is DROPPED_POLL:
        # The run was created and its Location followed: the poll itself was lost.
        assert "suite-runs/r1" in err.splitlines()[-1]


def test_a_refused_connection_still_cannot_reach(capsys):
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]
    code, _, err = run(
        capsys, "playback", "projection", "--api", "http://127.0.0.1:%d" % port,
        "--project", "p", "--run", "r",
    )
    assert code == EXIT_API
    assert err.startswith("error: Cannot reach")


class TestRedirects:
    """The bearer token must never reach an origin other than the --api URL."""

    @pytest.fixture
    def servers(self):
        import http.server
        import threading

        recorded = []
        routes = {}

        class Recorder(http.server.BaseHTTPRequestHandler):
            def handle_one(self):
                recorded.append((self.command, self.path, self.headers.get("Authorization")))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"items": [], "next_cursor": null}')

            do_GET = do_POST = handle_one

            def log_message(self, *_args):
                pass

        class Origin(http.server.BaseHTTPRequestHandler):
            def handle_one(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                status, headers, body = routes[self.command](self)
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = handle_one

            def log_message(self, *_args):
                pass

        a = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Origin)
        b = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
        for server in (a, b):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield {
                "a": f"http://127.0.0.1:{a.server_address[1]}",
                "b": f"http://localhost:{b.server_address[1]}",
                "routes": routes,
                "recorded": recorded,
            }
        finally:
            for server in (a, b):
                server.shutdown()
                server.server_close()

    def test_a_cross_origin_redirect_on_get_is_refused(self, capsys, monkeypatch, servers):
        servers["routes"]["GET"] = lambda h: (302, [("Location", servers["b"] + h.path)], b"")
        monkeypatch.setenv("ANVIL_TOKEN", "anv_test")
        code, _, err = run(
            capsys, "playback", "verify", "--api", servers["a"], "--project", "p", "--run", "r"
        )
        assert [auth for *_, auth in servers["recorded"] if auth] == []
        assert code == EXIT_API
        assert err.startswith("error: ")
        assert len(err.strip().splitlines()) == 1

    def test_a_cross_origin_redirect_on_test_run_is_refused(self, capsys, monkeypatch, servers):
        servers["routes"]["POST"] = lambda h: (303, [("Location", servers["b"] + "/x")], b"")
        monkeypatch.setenv("ANVIL_TOKEN", "anv_test")
        suite = pathlib.Path(__file__).resolve().parents[2] / "fixtures" / "suites" / "baseline.yaml"
        code, _, err = run(
            capsys, "test", "run", str(suite), "--api", servers["a"],
            "--project", "0199b167-0000-7000-8000-000000000011",
        )
        assert [auth for *_, auth in servers["recorded"] if auth] == []
        assert code == EXIT_API
        assert err.startswith("error: ")

    def test_a_same_origin_redirect_is_followed_with_the_token(
        self, capsys, monkeypatch, servers
    ):
        seen = []
        events = "/v1/projects/p/runs/r/events?limit=500"

        def route(handler):
            seen.append((handler.path, handler.headers.get("Authorization")))
            if handler.path == events:
                return 302, [("Location", "/moved" + events)], b""
            return 200, [("Content-Type", "application/json")], b'{"items": [], "next_cursor": null}'

        servers["routes"]["GET"] = route
        monkeypatch.setenv("ANVIL_TOKEN", "anv_test")
        code, out, _ = run(
            capsys, "playback", "verify", "--api", servers["a"], "--project", "p", "--run", "r"
        )
        assert code == 0
        assert json.loads(out)["projection_hash"] == (
            "5bf74a27d5520ce83d4c3466c52ae01fd0b3a7e74123044f230c4b25baec7ea2"
        )
        assert ("/moved" + events, "Bearer anv_test") in seen

    def test_a_cross_origin_redirect_on_the_corpus_archive_is_refused(self, monkeypatch, servers):
        run_id = "0199b167-0000-7000-8000-000000000021"
        project = "0199b167-0000-7000-8000-000000000011"
        recording = "0199b167-0000-7000-8000-000000000031"

        def route(handler):
            if handler.path.startswith(f"/v1/runs/{run_id}"):
                body = json.dumps({"recording_id": recording}).encode()
                return 200, [("Content-Type", "application/json")], body
            return 302, [("Location", servers["b"] + "/steal")], b""

        servers["routes"]["GET"] = route
        with pytest.raises(cli.CliError) as raised:
            cli._corpus_archive(run_id, None, servers["a"], project, "anv_test", 5)
        assert [auth for *_, auth in servers["recorded"] if auth] == []
        assert raised.value.code == EXIT_API

    @pytest.mark.parametrize("location", ["http://127.0.0.1:99999/x", "http://h:abc/"])
    def test_a_redirect_to_a_malformed_port_is_refused(
        self, capsys, monkeypatch, servers, location
    ):
        servers["routes"]["GET"] = lambda h: (302, [("Location", location)], b"")
        monkeypatch.setenv("ANVIL_TOKEN", "anv_test")
        code, _, err = run(
            capsys, "playback", "verify", "--api", servers["a"], "--project", "p", "--run", "r"
        )
        assert code == EXIT_API
        assert err.startswith("error: ")
        assert len(err.strip().splitlines()) == 1


class TestOriginBoundary:
    """Which redirects keep the token: only those to the request's own scheme, host and port."""

    @staticmethod
    def follow(origin_url, location, *, method="GET", code=302):
        request = urllib.request.Request(origin_url, method=method)
        request.add_header("Authorization", "Bearer anv_test")
        response = io.BytesIO(b'{"detail": "moved"}')
        headers = email.message.Message()
        headers["Location"] = location
        handler = cli._SameOriginRedirects()
        return handler.redirect_request(request, response, code, "Found", headers, location), response

    @pytest.mark.parametrize(
        ("origin_url", "location"),
        [
            ("http://api.example/a", "http://api.example:80/b"),
            ("http://api.example:80/a", "http://api.example/b"),
            ("https://api.example/a", "https://api.example:443/b"),
            ("https://api.example:443/a", "https://api.example/b"),
            ("http://api.example:8080/a", "http://api.example:8080/b"),
            ("http://API.Example/a", "http://api.example/b"),
            ("HTTPS://api.example/a", "https://API.EXAMPLE:443/b"),
        ],
    )
    def test_the_same_origin_keeps_the_token(self, origin_url, location):
        followed, _ = self.follow(origin_url, location)
        assert followed.full_url == location
        assert followed.get_header("Authorization") == "Bearer anv_test"

    @pytest.mark.parametrize(
        ("origin_url", "location"),
        [
            ("http://api.example/a", "https://api.example/b"),
            ("https://api.example/a", "http://api.example/b"),
            ("https://api.example/a", "http://api.example:443/b"),
            ("http://api.example/a", "https://api.example:80/b"),
            ("http://api.example/a", "http://api.example:443/b"),
            ("https://api.example/a", "https://api.example:80/b"),
            ("http://api.example/a", "http://api.example:8080/b"),
            ("http://api.example:8080/a", "http://api.example:8081/b"),
            ("http://api.example:8080/a", "http://api.example/b"),
            ("http://api.example/a", "http://other.example/b"),
            ("http://127.0.0.1:8080/a", "http://localhost:8080/b"),
        ],
    )
    def test_another_origin_is_refused(self, origin_url, location):
        with pytest.raises(cli.CliError) as raised:
            self.follow(origin_url, location)
        assert raised.value.code == EXIT_API
        assert str(raised.value) == f"API redirected {origin_url} to another origin: {location}"

    def test_a_refused_redirect_closes_the_response(self):
        request = urllib.request.Request("http://api.example/a")
        response = io.BytesIO(b"")
        with pytest.raises(cli.CliError):
            cli._SameOriginRedirects().redirect_request(
                request, response, 302, "Found", email.message.Message(), "http://other.example/b"
            )
        assert response.closed

    def test_a_same_origin_redirect_urllib_will_not_follow_reports_the_redirect_itself(self):
        # urllib never re-sends a POST body on 307: the caller sees the server's own answer.
        with pytest.raises(urllib.error.HTTPError) as raised:
            self.follow("http://api.example/a", "http://api.example/b", method="POST", code=307)
        error = raised.value
        assert (error.code, error.reason) == (307, "Found")
        assert error.headers["Location"] == "http://api.example/b"
        assert json.loads(error.read()) == {"detail": "moved"}


class TestApiTimeouts:
    """--timeout bounds every API call, so a silent server cannot hang the CLI."""

    @pytest.fixture
    def silent(self):
        import socket

        listener = socket.create_server(("127.0.0.1", 0))  # accepts connections, never answers
        try:
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            listener.close()

    def test_playback_gives_up_after_the_timeout(self, capsys, silent):
        code, _, err = run(
            capsys, "playback", "verify", "--api", silent, "--project", "p", "--run", "r",
            "--timeout", "0.2",
        )
        assert code == EXIT_API
        assert err == (
            f"error: Timed out after 0.2s contacting {silent}/v1/projects/p/runs/r/events?limit=500\n"
        )

    def test_a_suite_run_gives_up_after_the_timeout(self, silent):
        with pytest.raises(cli.CliError) as raised:
            cli._send("GET", f"{silent}/v1/x", "anv_test", 0.2)
        assert raised.value.code == EXIT_API
        assert str(raised.value) == f"Timed out after 0.2s contacting {silent}/v1/x"


class ScriptedApi:
    """A local API that records each request and answers with ``self.answer``."""

    def __init__(self):
        import http.server
        import threading

        self.requests = []
        self.answer = lambda request: (200, {"Content-Type": "application/json"}, b"{}")
        api = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                # The request line, not self.path, which folds a leading "//" into "/".
                request = {"method": self.command, "path": self.requestline.split()[1],
                           "headers": dict(self.headers.items()), "body": body}
                api.requests.append(request)
                status, headers, payload = api.answer(request)
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = do_PUT = answer

            def log_message(self, *_args):
                pass

        class Server(http.server.ThreadingHTTPServer):
            # server_close joins non-daemon handler threads, so a handler still
            # answering a client that timed out finishes inside its own test.
            daemon_threads = False

            def handle_error(self, request, client_address):
                import sys

                if not isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
                    super().handle_error(request, client_address)

        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def api():
    server = ScriptedApi()
    try:
        yield server
    finally:
        server.close()


def answer(status, payload=b"", content_type="application/json"):
    return lambda _request: (status, {"Content-Type": content_type}, payload)


class TestFetchContract:
    """What `anvil playback --api` sends, and the error each bad answer becomes."""

    def test_a_read_asks_for_json_with_the_token(self, api):
        api.answer = answer(200, b'{"items": []}')
        assert cli._fetch(f"{api.url}/v1/x", "anv_test", 5) == {"items": []}
        (request,) = api.requests
        assert request["method"] == "GET"
        assert request["headers"]["Accept"] == "application/json"
        assert request["headers"]["Authorization"] == "Bearer anv_test"

    @pytest.mark.parametrize(
        ("payload", "suffix"),
        [(b"  no such run \n", ": no such run"), (b"", ""), (b"bad \xff byte", ": bad \ufffd byte")],
    )
    def test_an_error_status_names_the_url_and_the_server_detail(self, api, payload, suffix):
        api.answer = answer(404, payload, "text/plain")
        with pytest.raises(cli.CliError) as raised:
            cli._fetch(f"{api.url}/v1/x", None, 5)
        assert raised.value.code == EXIT_API
        assert str(raised.value) == f"API returned 404 for {api.url}/v1/x{suffix}"

    def test_a_body_that_is_not_json_is_an_api_error(self, api):
        api.answer = answer(200, b"<html>")
        with pytest.raises(cli.CliError) as raised:
            cli._fetch(f"{api.url}/v1/x", None, 5)
        assert raised.value.code == EXIT_API
        assert str(raised.value).startswith("API returned invalid JSON: ")

    def test_a_json_value_that_is_not_an_object_is_an_api_error(self, api):
        api.answer = answer(200, b"[]")
        with pytest.raises(cli.CliError) as raised:
            cli._fetch(f"{api.url}/v1/x", None, 5)
        assert raised.value.code == EXIT_API
        assert str(raised.value) == "API returned a non-object response"


class TestSendContract:
    """What `anvil test run` sends, and the error each bad answer becomes."""

    def test_a_write_sends_its_method_json_body_token_and_idempotency_key(self, api):
        api.answer = answer(201, b"{}")
        cli._send("PUT", f"{api.url}/v1/x", "anv_test", 5, {"name": "n"}, "key-1")
        (request,) = api.requests
        assert request["method"] == "PUT"
        assert json.loads(request["body"]) == {"name": "n"}
        headers = request["headers"]
        assert headers["Accept"] == "application/json"
        assert headers["Content-Type"] == "application/json"
        assert headers["Authorization"] == "Bearer anv_test"
        assert headers["Idempotency-Key"] == "key-1"

    def test_a_read_sends_no_body_and_no_content_type(self, api):
        api.answer = answer(200, b"{}")
        cli._send("GET", f"{api.url}/v1/x", None, 5)
        (request,) = api.requests
        assert request["method"] == "GET"
        assert request["body"] == b""
        assert "Content-Type" not in request["headers"]
        assert "Authorization" not in request["headers"]

    @pytest.mark.parametrize(
        ("payload", "suffix"),
        [(b'{"detail": "suite is invalid"}', ": suite is invalid"), (b"{}", ""), (b"<html>", "")],
    )
    def test_an_error_status_names_the_method_path_and_detail(self, api, payload, suffix):
        api.answer = answer(400, payload)
        with pytest.raises(cli.CliError) as raised:
            cli._send("POST", f"{api.url}/v1/x?y=1", None, 5, {}, invalid=frozenset({400}))
        assert raised.value.code == cli.EXIT_INVALID
        assert str(raised.value) == f"API returned 400 for POST /v1/x{suffix}"


class TestCorpusArchiveSource:
    """Where `anvil corpus review|add` gets a run's archive, and how each failure reads."""

    RUN = "0199b167-0000-7000-8000-000000000021"
    PROJECT = "0199b167-0000-7000-8000-000000000011"
    RECORDING = "0199b167-0000-7000-8000-000000000031"

    def serve(self, api, archive=None, *, status=200, delay=0.0):
        import time

        def route(request):
            if request["path"].startswith("/v1/runs/"):
                return 200, {"Content-Type": "application/json"}, json.dumps(
                    {"recording_id": self.RECORDING}).encode()
            time.sleep(delay)
            return status, {"Content-Type": "application/vnd.anvil.archive+zip"}, archive or b""

        api.answer = route

    def fetch(self, api_url, token=None, timeout=5, *, run=None, project=None):
        return cli._corpus_archive(run or self.RUN, None, api_url, project or self.PROJECT, token, timeout)

    def test_the_archive_is_fetched_from_the_api_root_with_the_token(self, api):
        self.serve(api, b"archive-bytes")
        assert self.fetch(api.url + "/", "anv_test") == b"archive-bytes"
        described, fetched = api.requests
        assert described["path"] == f"/v1/runs/{self.RUN}?project_id={self.PROJECT}"
        assert fetched["path"] == f"/v1/projects/{self.PROJECT}/recordings/{self.RECORDING}/archive"
        assert fetched["method"] == "GET"
        assert fetched["headers"]["Accept"] == "application/vnd.anvil.archive+zip"
        assert fetched["headers"]["Authorization"] == "Bearer anv_test"

    def test_an_oversized_archive_is_read_only_one_byte_past_the_cap(self, api, monkeypatch):
        from anvil_server import bundles

        monkeypatch.setattr(bundles, "MAX_BUNDLE", 10)
        self.serve(api, b"x" * 50)
        assert self.fetch(api.url) == b"x" * 11

    @pytest.mark.parametrize(
        ("api_url", "project", "run", "message"),
        [
            ("http://api.example", "", None, "--api requires --project"),
            ("ftp://api.example", None, None, "--api must be an http or https URL"),
            ("http://api.example", None, "not-a-run-id", "With --api, RUN and --project must be ids"),
            ("http://api.example", "not-a-project-id", None, "With --api, RUN and --project must be ids"),
        ],
    )
    def test_bad_arguments_are_usage_errors(self, api_url, project, run, message):
        with pytest.raises(cli.CliError) as raised:
            cli._corpus_archive(run or self.RUN, None, api_url,
                                self.PROJECT if project is None else project, None, 5)
        assert raised.value.code == EXIT_USAGE
        assert str(raised.value) == message

    def test_a_run_without_a_recording_is_an_api_error(self, api):
        api.answer = answer(200, b"{}")
        with pytest.raises(cli.CliError) as raised:
            self.fetch(api.url)
        assert raised.value.code == EXIT_API
        assert str(raised.value) == f"Run {self.RUN} has no sealed recording"

    def test_an_archive_error_status_names_the_archive_path(self, api):
        self.serve(api, b"gone", status=404)
        with pytest.raises(cli.CliError) as raised:
            self.fetch(api.url)
        assert raised.value.code == EXIT_API
        assert str(raised.value) == (
            f"API returned 404 for GET /v1/projects/{self.PROJECT}/recordings/{self.RECORDING}/archive"
        )

    def test_a_slow_archive_times_out(self, api):
        self.serve(api, b"late", delay=1.0)
        with pytest.raises(cli.CliError) as raised:
            self.fetch(api.url, timeout=0.2)
        assert raised.value.code == EXIT_API
        assert str(raised.value) == (
            f"Timed out after 0.2s contacting {api.url}/v1/projects/{self.PROJECT}"
            f"/recordings/{self.RECORDING}/archive"
        )

    @pytest.mark.parametrize(
        "reply",
        [
            pytest.param(b"", id="dropped"),
            pytest.param(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nPK\x03\x04", id="truncated"),
        ],
    )
    def test_a_lost_archive_is_an_api_error(self, reply):
        described = json.dumps({"recording_id": self.RECORDING}).encode()
        with _serve(_created(described), reply) as url:
            with pytest.raises(cli.CliError) as raised:
                self.fetch(url)
        assert raised.value.code == EXIT_API
        assert str(raised.value).startswith(
            f"Lost connection to {url}/v1/projects/{self.PROJECT}/recordings/{self.RECORDING}/archive: "
        )

    def test_a_silent_api_times_out_on_the_run(self):
        import socket

        with socket.create_server(("127.0.0.1", 0)) as listener:
            url = f"http://127.0.0.1:{listener.getsockname()[1]}"
            with pytest.raises(cli.CliError) as raised:
                self.fetch(url, timeout=0.2)
        assert raised.value.code == EXIT_API
        assert str(raised.value) == (
            f"Timed out after 0.2s contacting {url}/v1/runs/{self.RUN}?project_id={self.PROJECT}"
        )

    def test_an_unreachable_archive_is_an_api_error(self, api, monkeypatch):
        self.serve(api, b"archive-bytes")
        real_open = cli._open

        def refuse_the_archive(request, timeout):
            if request.full_url.endswith("/archive"):
                raise urllib.error.URLError("connection refused")
            return real_open(request, timeout)

        monkeypatch.setattr(cli, "_open", refuse_the_archive)
        with pytest.raises(cli.CliError) as raised:
            self.fetch(api.url)
        assert raised.value.code == EXIT_API
        assert str(raised.value) == (
            f"Cannot reach {api.url}/v1/projects/{self.PROJECT}/recordings/{self.RECORDING}"
            "/archive: connection refused"
        )

    def test_a_run_id_without_recorder_storage_is_a_usage_error(self, monkeypatch):
        monkeypatch.delenv("ANVIL_RECORDER_DIR", raising=False)
        with pytest.raises(cli.CliError) as raised:
            cli._corpus_archive(self.RUN, None, None, None, None, 5)
        assert raised.value.code == EXIT_USAGE
        assert str(raised.value) == (
            f"{self.RUN} is not an archive file or a run in ANVIL_RECORDER_DIR; "
            "fetch a server's run with --api and --project"
        )

    def test_an_unreadable_archive_file_is_a_usage_error(self, tmp_path, monkeypatch):
        archive = tmp_path / "run.anvil"
        archive.write_bytes(b"archive-bytes")

        def unreadable(_path):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(pathlib.Path, "read_bytes", unreadable)
        with pytest.raises(cli.CliError) as raised:
            cli._corpus_archive(str(archive), None, None, None, None, 5)
        assert raised.value.code == EXIT_USAGE
        assert str(raised.value) == f"Cannot read {archive}: Permission denied"
