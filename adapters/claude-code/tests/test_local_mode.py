"""Local recorder mode: sessions sealed to ``ANVIL_RECORDER_DIR`` without a server.

These need no Claude Code. They drive the real hook code and uploader, as
``test_recorder.py`` does, and read what was written with the server's own
archive verification. Every test here runs with the network refused: any
connection attempt raises inside the uploader and fails the test.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from anvil_claude_code import hooks, local
from anvil_claude_code.upload import upload_buffer
from anvil_server.bundles import sealed_summary
from anvil_server.events import Event, event_hash
from anvil_server.sealing import seal
from local_anvil import PROJECT, LocalAnvil
from local_runs import assert_same_run, private, read
from test_recorder import (HOOK, KEY, SECRET, SESSION, closed_url, gaps, hook, prompt,
                           record_session)

RUN = "0199b167-0000-7000-8000-00000000465a"


@pytest.fixture
def no_network(monkeypatch):
    """Refuse every outbound connection; one attempted is a failure, never a skip."""
    attempts: list = []

    def refuse(self, address, *args):
        attempts.append(address)
        raise OSError(errno.ENETUNREACH, "network refused in a local mode test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    yield attempts
    assert attempts == [], f"local mode tried to reach {attempts}"


def local_config(tmp_path: Path, **extra: str) -> dict[str, str]:
    data = tmp_path / "plugin-data"
    data.mkdir(exist_ok=True)
    return {"CLAUDE_PLUGIN_DATA": str(data), "ANVIL_RECORDER_DIR": str(tmp_path / "runs"), **extra}


def runs(env: dict[str, str]) -> list[Path]:
    return sorted(Path(env["ANVIL_RECORDER_DIR"]).iterdir())


# --- the writer -------------------------------------------------------------


def test_the_writer_creates_one_owner_only_file_named_by_run_id(tmp_path):
    folder = tmp_path / "new" / "runs"
    path = local.write_run(folder, RUN, b"sealed bytes")
    assert path == folder / f"{RUN}.anvil" and path.read_bytes() == b"sealed bytes"
    assert private(path) and private(folder)
    assert list(folder.iterdir()) == [path]


def test_the_writer_renames_a_complete_temporary_file_into_place(tmp_path, monkeypatch):
    folder = tmp_path / "runs"
    seen = {}
    link = os.link

    def watch(source, destination, *args, **kwargs):
        # At the moment the run appears, its bytes are complete and private,
        # and nothing else under its name exists yet.
        seen["source"] = Path(source).read_bytes()
        seen["mode"] = os.stat(source).st_mode & 0o777
        seen["final"] = Path(destination).exists()
        seen["listing"] = sorted(p.name for p in folder.iterdir())
        return link(source, destination, *args, **kwargs)

    monkeypatch.setattr(local.os, "link", watch)
    path = local.write_run(folder, RUN, b"x" * 100_000)
    assert seen["source"] == b"x" * 100_000 and seen["mode"] == 0o600 and not seen["final"]
    [temporary] = seen["listing"]
    assert temporary.startswith(".") and temporary.endswith(".tmp")
    assert [p.name for p in folder.iterdir()] == [path.name]


def test_the_writer_never_overwrites_an_existing_run(tmp_path):
    folder = tmp_path / "runs"
    local.write_run(folder, RUN, b"first")
    with pytest.raises(FileExistsError):
        local.write_run(folder, RUN, b"second")
    assert (folder / f"{RUN}.anvil").read_bytes() == b"first"
    assert [p.name for p in folder.iterdir()] == [f"{RUN}.anvil"]


def test_a_full_disk_leaves_no_partial_run(tmp_path, monkeypatch):
    folder = tmp_path / "runs"
    folder.mkdir(mode=0o700)
    write = os.write

    def full(descriptor, data):
        write(descriptor, bytes(data)[:10])
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(local.os, "write", full)
    with pytest.raises(OSError) as raised:
        local.write_run(folder, RUN, b"y" * 100_000)
    assert raised.value.errno == errno.ENOSPC
    assert list(folder.iterdir()) == []


def test_the_writer_refuses_a_folder_others_can_read_or_a_link(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o755)
    with pytest.raises(hooks.Unsafe):
        local.write_run(shared, RUN, b"x")
    (tmp_path / "link").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    (tmp_path / "elsewhere").mkdir(mode=0o700)
    with pytest.raises(hooks.Unsafe):
        local.write_run(tmp_path / "link", RUN, b"x")
    assert list(shared.iterdir()) == [] and list((tmp_path / "elsewhere").iterdir()) == []


# --- local mode -------------------------------------------------------------


def test_hooks_record_with_only_a_recorder_directory(tmp_path):
    env = local_config(tmp_path)
    assert hooks.configured(env)
    hooks.record(hook("SessionStart", tmp_path, tmp_path / "t.jsonl", source="startup"), env, str(HOOK))
    assert (hooks.data_dir(env) / "sessions" / f"{SESSION}.jsonl").exists()
    assert not hooks.configured({"ANVIL_RECORDER_DIR": str(tmp_path / "runs")})


def test_a_session_is_sealed_to_disk_and_verifies_as_an_importable_recording(tmp_path, no_network):
    env = local_config(tmp_path)
    result = upload_buffer(record_session(tmp_path, env), env)
    [path] = runs(env)
    assert result["state"] == "sealed" and result["path"] == str(path)
    assert path.name == f"{result['run_id']}.anvil"
    assert private(path) and private(path.parent)
    recording, events = read(path)
    manifest = recording["manifest"]
    assert recording["run_id"] == manifest["run_id"] == result["run_id"]
    assert manifest["project_id"] == local.LOCAL_PROJECT_ID
    assert manifest["capture_completeness"] == result["capture_completeness"] == "sealed_complete"
    assert manifest["execution_outcome"] == "succeeded" and manifest["replay_eligibility"] == "ineligible"
    assert manifest["event_count"] == len(events) == result["events"]
    assert [e["type"] for e in events] == [
        "run.started", "state.checkpoint", "message.created", "tool.requested", "tool.completed",
        "state.checkpoint", "tool.requested", "tool.completed", "message.created",
        "state.checkpoint", "run.completed"]
    assert events[7]["payload"]["result"]["stdout"] == "[REDACTED]"
    assert SECRET not in json.dumps(events)
    assert gaps(env) == []
    assert not list((hooks.data_dir(env) / "uploading").iterdir())
    saved = json.loads((hooks.data_dir(env) / "results" / f"{SESSION}.1.json").read_text())
    assert saved == result


def test_importing_a_local_run_stores_it_unchanged(tmp_path, no_network):
    """What ``POST /imports:verified`` stores for the archive is what was sealed.

    The route stores the archive's events with ``event_hash`` of each, and
    its manifest and manifest digest as they are; all of it equals the run
    sealed to disk. (The route accepts only replay-eligible recordings; see
    docs/claude-code-plugin.md.)
    """
    env = local_config(tmp_path, ANVIL_PROJECT_ID=PROJECT)
    upload_buffer(record_session(tmp_path, env), env)
    [path] = runs(env)
    # verify_importable_recording is the route's own check: integrity, a reseal
    # matching the manifest, and no value the server's policy would change.
    recording, events = read(path)
    manifest = recording["manifest"]
    assert manifest["project_id"] == PROJECT
    assert recording["manifest_sha256"] == hashlib.sha256(json.dumps(
        manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    # The content hash the route stores for each event is the one the seal attested.
    models = [Event.model_validate(event) for event in recording["events"]]
    assert [m.model_dump(mode="json") for m in models] == events
    resealed = seal(recording["run_id"], PROJECT, sealed_summary(models, "2"),
                    [{"stream_id": events[0]["stream_id"], "terminal": True}], [], schema_version="2")
    assert resealed == {key: value for key, value in manifest.items() if key != "artifacts"}
    assert [event_hash(m).hex() for m in models] == [
        entry["content_hash"] for entry in sealed_summary(models, "2")]


def test_the_same_session_sealed_locally_and_by_the_server_is_the_same_run(tmp_path, monkeypatch):
    with LocalAnvil(KEY) as anvil:
        env = local_config(tmp_path, ANVIL_URL=anvil.url, ANVIL_API_KEY=KEY, ANVIL_PROJECT_ID=PROJECT)
        result = upload_buffer(record_session(tmp_path, env, stdout=SECRET + " " + KEY), env)
    [run_id] = anvil.runs
    [path] = runs(env)
    assert result["state"] == "seal_requested" and result["run_id"] == run_id
    assert result["local"]["state"] == "sealed" and result["local"]["path"] == str(path)
    assert result["local"]["run_id"] != run_id
    assert anvil.runs[run_id]["status"] == "sealed_complete"
    recording = assert_same_run(path, anvil.events(run_id), anvil.runs[run_id]["manifest"])
    # The capture key is redacted locally too: both runs share one policy.
    assert KEY not in json.dumps(recording) and SECRET not in json.dumps(recording)


def test_an_unverified_version_is_sealed_incomplete_on_disk(tmp_path, no_network):
    env = local_config(tmp_path)
    result = upload_buffer(record_session(tmp_path, env, version="2.1.352"), env)
    [path] = runs(env)
    recording, events = read(path)
    assert result["acknowledged_incomplete"] and result["gaps"] == 1
    assert recording["manifest"]["capture_completeness"] == "sealed_incomplete"
    assert events[1]["type"] == "capture.gap"


def test_an_unreachable_server_still_leaves_the_local_run(tmp_path):
    env = local_config(tmp_path, ANVIL_URL=closed_url(), ANVIL_API_KEY=KEY, ANVIL_PROJECT_ID=PROJECT)
    result = upload_buffer(record_session(tmp_path, env), env)
    [path] = runs(env)
    assert result["state"] == "capture_gap" and result["local"]["path"] == str(path)
    assert read(path)[0]["manifest"]["capture_completeness"] == "sealed_complete"
    assert [g["reason"] for g in gaps(env)] == ["exporter_failure"]


@pytest.mark.parametrize("problem", ["shared", "relative", "project"])
def test_a_run_that_cannot_be_sealed_locally_is_a_local_gap(tmp_path, no_network, problem):
    env = local_config(tmp_path)
    if problem == "shared":
        Path(env["ANVIL_RECORDER_DIR"]).mkdir(mode=0o755)
        os.chmod(env["ANVIL_RECORDER_DIR"], 0o755)
    elif problem == "relative":
        env["ANVIL_RECORDER_DIR"] = "runs"
    else:
        env["ANVIL_PROJECT_ID"] = "not-a-project"
    result = upload_buffer(record_session(tmp_path, env), env)
    assert result["state"] == "capture_gap" and result["run_id"] is None
    [gap] = gaps(env)
    assert gap["session_id"] == SESSION and gap["reason"] == "unknown"
    assert SECRET not in json.dumps(gap)
    assert not Path(tmp_path / "runs").exists() or list(Path(tmp_path / "runs").iterdir()) == []


# --- flagged runs -----------------------------------------------------------


def test_flagged_local_runs_are_listed_with_their_reasons(tmp_path, no_network):
    env = local_config(tmp_path)
    buffer = record_session(tmp_path, env, claim=False)
    work, transcript = tmp_path / "work", tmp_path / "transcript.jsonl"
    hooks.prompt_submit(prompt(work, transcript, '/anvil-flag "broke the migration"'), env)
    hooks.prompt_submit(prompt(work, transcript, f"/anvil-flag leaked DB_PASSWORD={SECRET}"), env)
    claimed = hooks.private_dir(hooks.data_dir(env) / "uploading") / f"{SESSION}.1.jsonl"
    os.rename(buffer, claimed)
    flagged = upload_buffer(claimed, env)
    # A second session, not flagged, and a file that is not a run.
    other = tmp_path / "second"
    other.mkdir()
    upload_buffer(record_session(other, env), env)
    (Path(env["ANVIL_RECORDER_DIR"]) / "notes.txt").write_text("not a run")
    assert len(list(Path(env["ANVIL_RECORDER_DIR"]).glob("*.anvil"))) == 2

    listed = local.flagged_runs(Path(env["ANVIL_RECORDER_DIR"]))
    assert [run["run_id"] for run in listed] == [flagged["run_id"]]
    [run] = listed
    assert run["path"] == flagged["path"] and run["session_id"] == SESSION
    assert [flag["reason"] for flag in run["flags"]] == [
        "broke the migration", "leaked DB_PASSWORD=[REDACTED]"]
    assert all(flag["last_tool_use_id"] == "toolu_2" for flag in run["flags"])

    # The same list from the command line, one JSON object per run.
    done = subprocess.run([sys.executable, "-m", "anvil_claude_code.local", "flagged",
                           env["ANVIL_RECORDER_DIR"]], capture_output=True, text=True, timeout=60,
                          env={"PATH": "/usr/bin:/bin", "PYTHONPATH": os.pathsep.join(sys.path)})
    assert done.returncode == 0, done.stderr
    assert [json.loads(line) for line in done.stdout.splitlines()] == listed
