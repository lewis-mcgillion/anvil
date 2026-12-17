import asyncio

import pytest

from anvil_server.runner_pb2 import RunnerMessage, SupervisorMessage
from anvil_server.runner_policy import IsolationUnavailable
from anvil_server.runner_supervisor import handshake, read_runner_message, receive_terminal_outcome, supervise_recorded_messages, run_recorded_protocol, run_isolated_recorded_session
from anvil_server.runner_fixtures import RecordedRunnerFixtures
from anvil_server.replay.fixtures import FixtureSession


def framed(message):
    payload = message.SerializeToString()
    return len(payload).to_bytes(4, "big") + payload


@pytest.mark.asyncio
async def test_runner_handshake_accepts_versioned_hello():
    reader = asyncio.StreamReader()
    reader.feed_data(framed(RunnerMessage(hello={"protocol_version": "1", "runner_version": "1.0",
                                                  "adapter": "google-adk", "adapter_version": "2.0"})))
    reader.feed_eof()
    outgoing = []

    class Writer:
        def write(self, data):
            outgoing.append(data)

        async def drain(self):
            pass

    config = SupervisorMessage(config={"run_id": "run", "attempt_id": "attempt"})
    await handshake(reader, Writer(), config, adapter="google-adk")
    assert outgoing == [framed(config)]


@pytest.mark.asyncio
async def test_runner_handshake_rejects_wrong_version():
    reader = asyncio.StreamReader()
    reader.feed_data(framed(RunnerMessage(hello={"protocol_version": "2", "runner_version": "1.0",
                                                  "adapter": "google-adk", "adapter_version": "2.0"})))
    reader.feed_eof()
    with pytest.raises(IsolationUnavailable, match="mismatch"):
        await handshake(reader, None, SupervisorMessage(config={"run_id": "run"}), adapter="google-adk")


@pytest.mark.asyncio
async def test_runner_message_rejects_large_or_truncated_frames():
    reader = asyncio.StreamReader()
    reader.feed_data((65_537).to_bytes(4, "big"))
    with pytest.raises(IsolationUnavailable, match="size"):
        await read_runner_message(reader)
    truncated = asyncio.StreamReader()
    truncated.feed_data((10).to_bytes(4, "big") + b"x")
    truncated.feed_eof()
    with pytest.raises(IsolationUnavailable, match="invalid"):
        await read_runner_message(truncated)


@pytest.mark.asyncio
async def test_runner_terminal_session_acknowledges_completion():
    reader = asyncio.StreamReader()
    reader.feed_data(framed(RunnerMessage(finished={"outcome": 1})))
    reader.feed_eof()
    outgoing = []

    class Writer:
        def write(self, data):
            outgoing.append(data)

        async def drain(self):
            pass

    assert await receive_terminal_outcome(reader, Writer()) == 1
    assert outgoing == [framed(SupervisorMessage(finished={}))]


@pytest.mark.asyncio
async def test_runner_terminal_session_rejects_unsolicited_tool_request():
    reader = asyncio.StreamReader()
    reader.feed_data(framed(RunnerMessage(tool_request={"request_id": "unauthorized"})))
    reader.feed_eof()
    with pytest.raises(IsolationUnavailable, match="unsupported"):
        await receive_terminal_outcome(reader, None)


@pytest.mark.asyncio
async def test_supervisor_acks_recorded_events_and_terminal_outcome():
    reader = asyncio.StreamReader()
    reader.feed_data(framed(RunnerMessage(emit_events={
        "run_id": "run", "stream_id": "stream", "events": [
            {"run_id": "run", "stream_id": "stream", "sequence": 0},
        ],
    })) + framed(RunnerMessage(finished={"outcome": 1})))
    reader.feed_eof()
    outgoing = []

    class Writer:
        def write(self, data):
            outgoing.append(data)

        async def drain(self):
            pass

    persisted = []

    async def persist(batch):
        persisted.append(batch.stream_id)

    async def finalize():
        persisted.append("finalized")

    assert await supervise_recorded_messages(reader, Writer(), run_id="run", persist_events=persist,
                                              finalize_fixtures=finalize) == 1
    assert persisted == ["stream", "finalized"]
    assert outgoing[0] == framed(SupervisorMessage(event_ack={
        "run_id": "run", "stream_id": "stream", "acked_through_sequence": 0,
    }))
    assert outgoing[1] == framed(SupervisorMessage(finished={}))


@pytest.mark.asyncio
async def test_supervisor_rejects_event_sequence_gap():
    reader = asyncio.StreamReader()
    reader.feed_data(framed(RunnerMessage(emit_events={
        "run_id": "run", "stream_id": "stream", "events": [
            {"run_id": "run", "stream_id": "stream", "sequence": 2},
        ],
    })))
    reader.feed_eof()
    async def persist(batch):
        raise AssertionError("Invalid batches must never persist")

    with pytest.raises(IsolationUnavailable, match="sequence"):
        await supervise_recorded_messages(reader, None, run_id="run", persist_events=persist)


@pytest.mark.asyncio
async def test_supervisor_never_acks_unpersisted_events():
    reader = asyncio.StreamReader()
    reader.feed_data(framed(RunnerMessage(emit_events={
        "run_id": "run", "stream_id": "stream", "events": [
            {"run_id": "run", "stream_id": "stream", "sequence": 0},
        ],
    })))
    reader.feed_eof()
    outgoing = []

    class Writer:
        def write(self, data):
            outgoing.append(data)

        async def drain(self):
            pass

    async def failed_persistence(batch):
        raise RuntimeError("storage unavailable")

    with pytest.raises(RuntimeError, match="storage unavailable"):
        await supervise_recorded_messages(reader, Writer(), run_id="run",
                                          persist_events=failed_persistence)
    assert outgoing == []


@pytest.mark.asyncio
async def test_supervisor_only_forwards_correlated_fixture_model_response():
    reader = asyncio.StreamReader()
    reader.feed_data(framed(RunnerMessage(model_request={"request_id": "model-1"}))
                     + framed(RunnerMessage(finished={"outcome": 1})))
    reader.feed_eof()
    outgoing = []

    class Writer:
        def write(self, data):
            outgoing.append(data)

        async def drain(self):
            pass

    async def persist(batch):
        pass

    async def resolve(request):
        return SupervisorMessage(model_response={"request_id": request.request_id,
                                                  "error": {"code": "MODEL_UNMATCHED"}})

    async def persist_empty():
        pass

    assert await supervise_recorded_messages(reader, Writer(), run_id="run",
                                              persist_events=persist, resolve_model=resolve,
                                              finalize_fixtures=persist_empty) == 1
    assert outgoing[0] == framed(SupervisorMessage(model_response={
        "request_id": "model-1", "error": {"code": "MODEL_UNMATCHED"},
    }))


@pytest.mark.asyncio
async def test_supervisor_rejects_mismatched_fixture_response_id():
    reader = asyncio.StreamReader()
    reader.feed_data(framed(RunnerMessage(tool_request={"request_id": "tool-1"})))
    reader.feed_eof()

    async def persist(batch):
        pass

    async def resolve(request):
        return SupervisorMessage(tool_response={"request_id": "other", "result_json": b"{}"})

    with pytest.raises(IsolationUnavailable, match="correlation"):
        await supervise_recorded_messages(reader, None, run_id="run",
                                          persist_events=persist, resolve_tool=resolve)


@pytest.mark.asyncio
async def test_successful_runner_cannot_skip_fixture_finalization():
    reader = asyncio.StreamReader()
    reader.feed_data(framed(RunnerMessage(finished={"outcome": 1})))
    reader.feed_eof()

    async def persist(batch):
        pass

    with pytest.raises(IsolationUnavailable, match="fixture verification"):
        await supervise_recorded_messages(reader, None, run_id="run", persist_events=persist)


@pytest.mark.asyncio
async def test_recorded_protocol_handshake_through_terminal_completion():
    reader = asyncio.StreamReader()
    reader.feed_data(framed(RunnerMessage(hello={
        "protocol_version": "1", "runner_version": "1.0", "adapter": "google-adk",
        "adapter_version": "2.0",
    })) + framed(RunnerMessage(finished={"outcome": 1})))
    reader.feed_eof()
    outgoing = []

    class Writer:
        def write(self, data):
            outgoing.append(data)

        async def drain(self):
            pass

    async def persist(batch):
        pass

    config = SupervisorMessage(config={"run_id": "run", "attempt_id": "attempt"})
    assert await run_recorded_protocol(reader, Writer(), adapter="google-adk", config=config,
                                       fixtures=RecordedRunnerFixtures(FixtureSession([])),
                                       persist_events=persist) == 1
    assert outgoing == [framed(config), framed(SupervisorMessage(finished={}))]


@pytest.mark.asyncio
async def test_isolated_runner_exit_before_handshake_fails_closed(tmp_path, monkeypatch):
    async def verified(launch):
        pass
    monkeypatch.setattr("anvil_server.runner_supervisor.verify_local_runner_image", verified)
    monkeypatch.setattr("anvil_server.runner_supervisor._sandbox_owned", lambda path: True)
    monkeypatch.setattr("anvil_server.runner_supervisor.os.chown", lambda *args: None)
    async def exited(*args, **kwargs):
        return 0

    monkeypatch.setattr("anvil_server.runner_supervisor.supervise_container", exited)
    config = SupervisorMessage(config={"run_id": "run", "attempt_id": "attempt"})

    async def persist(batch):
        pass

    with pytest.raises(IsolationUnavailable, match="without supervisor completion"):
        await run_isolated_recorded_session(None, tmp_path, tmp_path / "seccomp.json",
                                            adapter="google-adk", config=config,
                                            fixtures=RecordedRunnerFixtures(FixtureSession([])),
                                            persist_events=persist, timeout_seconds=1)
    assert not (tmp_path / "supervisor.sock").exists()


@pytest.mark.asyncio
async def test_isolated_runner_requires_sandbox_owned_socket_directory(tmp_path, monkeypatch):
    async def verified(launch):
        pass
    monkeypatch.setattr("anvil_server.runner_supervisor.verify_local_runner_image", verified)
    if tmp_path.stat().st_uid == 65534:
        pytest.skip("test requires a host-owned temporary directory")

    with pytest.raises(IsolationUnavailable):
        await run_isolated_recorded_session(
            None, tmp_path, tmp_path / "seccomp.json", adapter="google-adk",
            config=SupervisorMessage(config={"run_id": "run"}),
            fixtures=RecordedRunnerFixtures(FixtureSession([])),
            persist_events=lambda batch: None,
        )
    assert not (tmp_path / "supervisor.sock").exists()


@pytest.mark.asyncio
async def test_isolated_runner_cleans_socket_when_chown_is_denied(tmp_path, monkeypatch):
    async def verified(launch):
        pass

    def denied(*args):
        raise PermissionError("chown denied")

    monkeypatch.setattr("anvil_server.runner_supervisor.verify_local_runner_image", verified)
    monkeypatch.setattr("anvil_server.runner_supervisor._sandbox_owned", lambda path: True)
    monkeypatch.setattr("anvil_server.runner_supervisor.os.chown", denied)
    with pytest.raises(PermissionError, match="chown denied"):
        await run_isolated_recorded_session(
            None, tmp_path, tmp_path / "seccomp.json", adapter="google-adk",
            config=SupervisorMessage(config={"run_id": "run"}),
            fixtures=RecordedRunnerFixtures(FixtureSession([])),
            persist_events=lambda batch: None,
        )
    assert not (tmp_path / "supervisor.sock").exists()


@pytest.mark.asyncio
async def test_isolated_runner_cancels_unfinished_connection_on_exit(tmp_path, monkeypatch):
    async def verified(launch):
        pass
    monkeypatch.setattr("anvil_server.runner_supervisor.verify_local_runner_image", verified)
    monkeypatch.setattr("anvil_server.runner_supervisor._sandbox_owned", lambda path: True)
    monkeypatch.setattr("anvil_server.runner_supervisor.os.chown", lambda *args: None)
    connected = asyncio.Event()

    async def exited(*args, **kwargs):
        reader, writer = await asyncio.open_unix_connection(tmp_path / "supervisor.sock")
        connected.set()
        await asyncio.sleep(0)
        writer.close()
        await writer.wait_closed()
        return 0

    monkeypatch.setattr("anvil_server.runner_supervisor.supervise_container", exited)

    async def persist(batch):
        pass

    with pytest.raises(IsolationUnavailable, match="without supervisor completion|protobuf frame is invalid"):
        await run_isolated_recorded_session(
            None, tmp_path, tmp_path / "seccomp.json", adapter="google-adk",
            config=SupervisorMessage(config={"run_id": "run", "attempt_id": "attempt"}),
            fixtures=RecordedRunnerFixtures(FixtureSession([])),
            persist_events=persist, timeout_seconds=1,
        )
    assert connected.is_set()
    assert not (tmp_path / "supervisor.sock").exists()


@pytest.mark.asyncio
async def test_isolated_runner_completes_socket_handshake(tmp_path, monkeypatch):
    async def verified(launch):
        pass

    async def receive(reader):
        size = int.from_bytes(await reader.readexactly(4), "big")
        return SupervisorMessage.FromString(await reader.readexactly(size))

    async def container(*args, **kwargs):
        reader, writer = await asyncio.open_unix_connection(tmp_path / "supervisor.sock")
        try:
            writer.write(framed(RunnerMessage(hello={
                "protocol_version": "1", "runner_version": "1.0",
                "adapter": "google-adk", "adapter_version": "2.0",
            })))
            await writer.drain()
            assert (await receive(reader)).WhichOneof("message") == "config"
            writer.write(framed(RunnerMessage(finished={"outcome": 1})))
            await writer.drain()
            assert (await receive(reader)).WhichOneof("message") == "finished"
        finally:
            writer.close()
            await writer.wait_closed()
        return 0

    async def persist(batch):
        pytest.fail("Unexpected event batch")

    monkeypatch.setattr("anvil_server.runner_supervisor.verify_local_runner_image", verified)
    monkeypatch.setattr("anvil_server.runner_supervisor._sandbox_owned", lambda path: True)
    monkeypatch.setattr("anvil_server.runner_supervisor.os.chown", lambda *args: None)
    monkeypatch.setattr("anvil_server.runner_supervisor.supervise_container", container)
    assert await run_isolated_recorded_session(
        None, tmp_path, tmp_path / "seccomp.json", adapter="google-adk",
        config=SupervisorMessage(config={"run_id": "run", "attempt_id": "attempt"}),
        fixtures=RecordedRunnerFixtures(FixtureSession([])), persist_events=persist,
        timeout_seconds=2,
    ) == 1
    assert not (tmp_path / "supervisor.sock").exists()


@pytest.mark.asyncio
async def test_isolated_runner_rejects_container_failure_after_successful_protocol(tmp_path, monkeypatch):
    async def verified(launch):
        pass

    async def receive(reader):
        size = int.from_bytes(await reader.readexactly(4), "big")
        return SupervisorMessage.FromString(await reader.readexactly(size))

    async def container(*args, **kwargs):
        reader, writer = await asyncio.open_unix_connection(tmp_path / "supervisor.sock")
        try:
            writer.write(framed(RunnerMessage(hello={
                "protocol_version": "1", "runner_version": "1.0",
                "adapter": "google-adk", "adapter_version": "2.0",
            })))
            await writer.drain()
            await receive(reader)
            writer.write(framed(RunnerMessage(finished={"outcome": 1})))
            await writer.drain()
            await receive(reader)
        finally:
            writer.close()
            await writer.wait_closed()
        raise IsolationUnavailable("container failed after protocol")

    async def persist(batch):
        pytest.fail("Unexpected event batch")

    monkeypatch.setattr("anvil_server.runner_supervisor.verify_local_runner_image", verified)
    monkeypatch.setattr("anvil_server.runner_supervisor._sandbox_owned", lambda path: True)
    monkeypatch.setattr("anvil_server.runner_supervisor.os.chown", lambda *args: None)
    monkeypatch.setattr("anvil_server.runner_supervisor.supervise_container", container)
    with pytest.raises(IsolationUnavailable, match="container failed after protocol"):
        await run_isolated_recorded_session(
            None, tmp_path, tmp_path / "seccomp.json", adapter="google-adk",
            config=SupervisorMessage(config={"run_id": "run", "attempt_id": "attempt"}),
            fixtures=RecordedRunnerFixtures(FixtureSession([])), persist_events=persist,
            timeout_seconds=2,
        )
    assert not (tmp_path / "supervisor.sock").exists()


@pytest.mark.asyncio
async def test_isolated_runner_acknowledges_events_only_after_persistence(tmp_path, monkeypatch):
    persisted = asyncio.Event()

    async def verified(launch):
        pass

    async def receive(reader):
        size = int.from_bytes(await reader.readexactly(4), "big")
        return SupervisorMessage.FromString(await reader.readexactly(size))

    async def container(*args, **kwargs):
        reader, writer = await asyncio.open_unix_connection(tmp_path / "supervisor.sock")
        try:
            writer.write(framed(RunnerMessage(hello={
                "protocol_version": "1", "runner_version": "1.0",
                "adapter": "google-adk", "adapter_version": "2.0",
            })))
            await writer.drain()
            assert (await receive(reader)).WhichOneof("message") == "config"
            writer.write(framed(RunnerMessage(emit_events={
                "run_id": "run", "stream_id": "stream", "events": [{
                    "run_id": "run", "stream_id": "stream", "sequence": 0,
                }],
            })))
            await writer.drain()
            ack_task = asyncio.create_task(receive(reader))
            await asyncio.sleep(0.02)
            assert not ack_task.done()
            persisted.set()
            ack = await asyncio.wait_for(ack_task, 1)
            assert ack.event_ack.acked_through_sequence == 0
            writer.write(framed(RunnerMessage(finished={"outcome": 1})))
            await writer.drain()
            assert (await receive(reader)).WhichOneof("message") == "finished"
        finally:
            writer.close()
            await writer.wait_closed()
        return 0

    async def persist(batch):
        await persisted.wait()

    monkeypatch.setattr("anvil_server.runner_supervisor.verify_local_runner_image", verified)
    monkeypatch.setattr("anvil_server.runner_supervisor._sandbox_owned", lambda path: True)
    monkeypatch.setattr("anvil_server.runner_supervisor.os.chown", lambda *args: None)
    monkeypatch.setattr("anvil_server.runner_supervisor.supervise_container", container)
    assert await run_isolated_recorded_session(
        None, tmp_path, tmp_path / "seccomp.json", adapter="google-adk",
        config=SupervisorMessage(config={"run_id": "run", "attempt_id": "attempt"}),
        fixtures=RecordedRunnerFixtures(FixtureSession([])), persist_events=persist,
        timeout_seconds=2,
    ) == 1


@pytest.mark.asyncio
async def test_reclaim_closes_connections_before_reraising_unexpected_container_error():
    from anvil_server.runner_supervisor import _reclaim_session

    events = []

    class Server:
        def close(self):
            events.append("close")

        async def wait_closed(self):
            events.append("wait_closed")

    class Transport:
        def abort(self):
            events.append("abort")

    class Writer:
        transport = Transport()

    started = asyncio.Event()

    async def container():
        try:
            started.set()
            await asyncio.Future()
        except asyncio.CancelledError:
            raise OSError("cidfile unreadable")

    async def connection():
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            events.append("connection cancelled")
            raise

    container_task = asyncio.create_task(container())
    connection_task = asyncio.create_task(connection())
    await started.wait()
    await asyncio.sleep(0)
    session_result = asyncio.get_running_loop().create_future()
    with pytest.raises(OSError, match="cidfile unreadable"):
        await _reclaim_session(Server(), container_task, {connection_task}, {Writer()}, session_result)
    assert connection_task.cancelled()
    assert session_result.cancelled()
    assert events == ["close", "abort", "connection cancelled", "wait_closed"]


@pytest.mark.asyncio
async def test_reclaim_without_a_started_container_still_closes_the_server():
    from anvil_server.runner_supervisor import _reclaim_session

    events = []

    class Server:
        def close(self):
            events.append("close")

        async def wait_closed(self):
            events.append("wait_closed")

    session_result = asyncio.get_running_loop().create_future()
    await _reclaim_session(Server(), None, set(), set(), session_result)
    assert session_result.cancelled()
    assert events == ["close", "wait_closed"]


@pytest.mark.asyncio
async def test_reclaim_after_a_cancelled_session_result_closes_quietly():
    from anvil_server.runner_supervisor import _reclaim_session

    class Server:
        def close(self):
            pass

        async def wait_closed(self):
            pass

    session_result = asyncio.get_running_loop().create_future()
    session_result.cancel()
    await _reclaim_session(Server(), None, set(), set(), session_result)
    failed = asyncio.get_running_loop().create_future()
    failed.set_exception(IsolationUnavailable("runner failed"))
    # The session's failure was already reported to the caller; reclaiming does not raise it again.
    await _reclaim_session(Server(), None, set(), set(), failed)


HELLO = RunnerMessage(hello={"protocol_version": "1", "runner_version": "1.0",
                             "adapter": "google-adk", "adapter_version": "2.0"})


async def _receive_supervisor(reader):
    size = int.from_bytes(await reader.readexactly(4), "big")
    return SupervisorMessage.FromString(await reader.readexactly(size))


def _isolated_session(tmp_path, *, timeout_seconds=2, launch=None, profile=None):
    async def persist(batch):
        pass

    return run_isolated_recorded_session(
        launch, tmp_path, profile or tmp_path / "seccomp.json", adapter="google-adk",
        config=SupervisorMessage(config={"run_id": "run", "attempt_id": "attempt"}),
        fixtures=RecordedRunnerFixtures(FixtureSession([])), persist_events=persist,
        timeout_seconds=timeout_seconds,
    )


@pytest.fixture
def sandbox_socket(monkeypatch):
    """The sandbox identity is the test's own, so the real chown and ownership checks run."""
    import os

    from anvil_server import runner_policy

    async def verified(launch):
        pass

    monkeypatch.setattr(runner_policy, "SANDBOX_UID", os.geteuid())
    monkeypatch.setattr(runner_policy, "SANDBOX_GID", os.getegid())
    monkeypatch.setattr("anvil_server.runner_supervisor.verify_local_runner_image", verified)


@pytest.mark.asyncio
async def test_isolated_session_rejects_a_symlinked_or_missing_socket_directory(tmp_path, sandbox_socket):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    for directory in (link, tmp_path / "absent", tmp_path / "file"):
        if directory.name == "file":
            directory.write_text("")
        with pytest.raises(IsolationUnavailable, match="^Runner socket directory is invalid$"):
            await _isolated_session(directory)
    assert list(real.iterdir()) == []


@pytest.mark.asyncio
async def test_isolated_session_rejects_a_host_owned_socket_directory(tmp_path, sandbox_socket, monkeypatch):
    import os

    monkeypatch.setattr("anvil_server.runner_policy.SANDBOX_UID", os.geteuid() + 1)
    with pytest.raises(IsolationUnavailable, match="^Runner socket directory must belong to sandbox identity$"):
        await _isolated_session(tmp_path)
    assert not (tmp_path / "supervisor.sock").exists()


@pytest.mark.asyncio
async def test_isolated_session_never_reuses_an_existing_socket_path(tmp_path, sandbox_socket):
    socket_path = tmp_path / "supervisor.sock"
    socket_path.write_text("stale")
    with pytest.raises(IsolationUnavailable, match="^Runner supervisor socket path already exists$"):
        await _isolated_session(tmp_path)
    assert socket_path.read_text() == "stale"
    socket_path.unlink()
    socket_path.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(IsolationUnavailable, match="^Runner supervisor socket path already exists$"):
        await _isolated_session(tmp_path)
    assert socket_path.is_symlink() and not (tmp_path / "elsewhere").exists()


@pytest.mark.asyncio
async def test_isolated_session_socket_is_private_to_the_sandbox_and_runner_gets_the_launch(
        tmp_path, sandbox_socket, monkeypatch):
    import os
    import stat

    seen = {}
    launch = object()
    profile = tmp_path / "profile.json"

    async def container(*args, **kwargs):
        socket_path = tmp_path / "supervisor.sock"
        status = socket_path.stat()
        seen.update(args=args, kwargs=kwargs, mode=stat.S_IMODE(status.st_mode),
                    socket=stat.S_ISSOCK(status.st_mode), owner=(status.st_uid, status.st_gid))
        reader, writer = await asyncio.open_unix_connection(socket_path)
        try:
            writer.write(framed(HELLO))
            await writer.drain()
            await _receive_supervisor(reader)
            writer.write(framed(RunnerMessage(finished={"outcome": 1})))
            await writer.drain()
            await _receive_supervisor(reader)
        finally:
            writer.close()
            await writer.wait_closed()
        return 0

    monkeypatch.setattr("anvil_server.runner_supervisor.supervise_container", container)
    assert await _isolated_session(tmp_path, timeout_seconds=3, launch=launch, profile=profile) == 1
    assert seen["args"] == (launch, tmp_path, profile)
    assert seen["kwargs"] == {"timeout_seconds": 3}
    assert (seen["mode"], seen["socket"], seen["owner"]) == (0o600, True, (os.geteuid(), os.getegid()))
    assert not (tmp_path / "supervisor.sock").exists()


@pytest.mark.asyncio
async def test_isolated_session_rejects_a_socket_the_sandbox_does_not_own(tmp_path, sandbox_socket, monkeypatch):
    async def container(*args, **kwargs):
        pytest.fail("the runner must not start on a socket the sandbox does not own")

    monkeypatch.setattr("anvil_server.runner_supervisor._sandbox_owned",
                        lambda path: path.name != "supervisor.sock")
    monkeypatch.setattr("anvil_server.runner_supervisor.supervise_container", container)
    with pytest.raises(IsolationUnavailable, match="^Runner socket must belong to sandbox identity$"):
        await _isolated_session(tmp_path)
    assert not (tmp_path / "supervisor.sock").exists()


@pytest.mark.asyncio
async def test_isolated_session_times_out_a_runner_that_never_connects(tmp_path, sandbox_socket, monkeypatch):
    stopped = asyncio.Event()

    async def container(*args, **kwargs):
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    monkeypatch.setattr("anvil_server.runner_supervisor.supervise_container", container)
    with pytest.raises(IsolationUnavailable, match="^Runner session timed out$"):
        await asyncio.wait_for(_isolated_session(tmp_path, timeout_seconds=0.2), 2)
    assert stopped.is_set()
    assert not (tmp_path / "supervisor.sock").exists()


@pytest.mark.asyncio
async def test_isolated_session_rejects_an_unsuccessful_runner_outcome(tmp_path, sandbox_socket, monkeypatch):
    async def container(*args, **kwargs):
        reader, writer = await asyncio.open_unix_connection(tmp_path / "supervisor.sock")
        try:
            writer.write(framed(HELLO))
            await writer.drain()
            await _receive_supervisor(reader)
            writer.write(framed(RunnerMessage(finished={"outcome": 2})))
            await writer.drain()
            await _receive_supervisor(reader)
        finally:
            writer.close()
            await writer.wait_closed()
        return 0

    monkeypatch.setattr("anvil_server.runner_supervisor.supervise_container", container)
    with pytest.raises(IsolationUnavailable, match="^Runner reported unsuccessful outcome$"):
        await _isolated_session(tmp_path)


@pytest.mark.asyncio
async def test_isolated_session_reports_why_the_runner_protocol_failed(tmp_path, sandbox_socket, monkeypatch):
    async def container(*args, **kwargs):
        reader, writer = await asyncio.open_unix_connection(tmp_path / "supervisor.sock")
        writer.write(framed(RunnerMessage(hello={"protocol_version": "1", "runner_version": "1.0",
                                                 "adapter": "other-adapter", "adapter_version": "2.0"})))
        await writer.drain()
        # The supervisor hangs up on a mismatched runner before the runner exits.
        assert await reader.read() == b""
        writer.close()
        await writer.wait_closed()
        return 0

    monkeypatch.setattr("anvil_server.runner_supervisor.supervise_container", container)
    with pytest.raises(IsolationUnavailable, match="^Runner protocol or adapter handshake mismatch$"):
        await asyncio.wait_for(_isolated_session(tmp_path), 3)


@pytest.mark.asyncio
async def test_isolated_session_without_completion_names_the_failure(tmp_path, sandbox_socket, monkeypatch):
    async def exited(*args, **kwargs):
        return 0

    monkeypatch.setattr("anvil_server.runner_supervisor.supervise_container", exited)
    with pytest.raises(IsolationUnavailable, match="^Runner exited without supervisor completion$"):
        await _isolated_session(tmp_path)


@pytest.mark.asyncio
async def test_isolated_session_serves_only_the_first_runner_connection(tmp_path, sandbox_socket, monkeypatch):
    second_closed = []

    async def container(*args, **kwargs):
        reader, writer = await asyncio.open_unix_connection(tmp_path / "supervisor.sock")
        writer.write(framed(HELLO))
        await writer.drain()
        await _receive_supervisor(reader)
        # A second connection is hung up on, not served.
        other_reader, other_writer = await asyncio.open_unix_connection(tmp_path / "supervisor.sock")
        second_closed.append(await asyncio.wait_for(other_reader.read(), 1))
        other_writer.close()
        await other_writer.wait_closed()
        writer.write(framed(RunnerMessage(finished={"outcome": 1})))
        await writer.drain()
        await _receive_supervisor(reader)
        writer.close()
        await writer.wait_closed()
        return 0

    monkeypatch.setattr("anvil_server.runner_supervisor.supervise_container", container)
    assert await _isolated_session(tmp_path) == 1
    assert second_closed == [b""]
