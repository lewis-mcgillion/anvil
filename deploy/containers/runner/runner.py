"""Isolated runner entrypoint: runs the example agent over the supervisor socket.

The container has no network, so the supervisor socket is the only way out.
Every model and tool call becomes a protobuf request on that socket
(`proto/anvil/runner/v1/runner.proto`, 4-byte big-endian length frames) and
is answered by the supervisor from recorded fixtures.
"""

import json
import socket
import sys
import uuid

import example_agent
from anvil_server.runner_pb2 import RUN_OUTCOME_SUCCEEDED, RunnerMessage, SupervisorMessage

SOCKET_PATH = "/run/anvil/supervisor.sock"
RUNNER_VERSION = "1"


class Supervisor:
    def __init__(self, connection: socket.socket):
        self.connection = connection

    def send(self, message: RunnerMessage) -> None:
        frame = message.SerializeToString()
        self.connection.sendall(len(frame).to_bytes(4, "big") + frame)

    def _read(self, size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = self.connection.recv(size - len(data))
            if not chunk:
                raise ConnectionError("supervisor closed the connection")
            data += chunk
        return data

    def receive(self, kind: str) -> SupervisorMessage:
        message = SupervisorMessage()
        message.ParseFromString(self._read(int.from_bytes(self._read(4), "big")))
        if message.WhichOneof("message") != kind:
            raise RuntimeError(f"supervisor sent {message.WhichOneof('message')}, expected {kind}")
        return message


def serve(connection: socket.socket) -> None:
    supervisor = Supervisor(connection)
    supervisor.send(RunnerMessage(hello={
        "protocol_version": "1", "runner_version": RUNNER_VERSION,
        "adapter": example_agent.ADAPTER, "adapter_version": example_agent.ADAPTER_VERSION,
    }))
    config = supervisor.receive("config").config
    # The manifest names recorded invocations, never payloads. The example
    # agent has no parallel branches, so every call replays one invocation.
    paths = {tuple(entry["path"]) for entry in json.loads(config.fixtures_manifest)["fixtures"]}
    if len(paths) != 1:
        raise RuntimeError("the example agent replays exactly one invocation")
    invocation = next(iter(paths))[0]

    def call_model(request: dict) -> dict:
        supervisor.send(RunnerMessage(model_request={
            "request_id": str(uuid.uuid4()), "invocation_id": invocation,
            "model": request["model"], "tools": request["tools"],
            "messages": [{"role": message["role"], "content": json.dumps(message["content"]).encode()}
                         for message in request["messages"]],
            "system_instruction": request["system_instruction"],
            "generation": request["generation"],
        }))
        completion = supervisor.receive("model_response").model_response.completion
        return json.loads(completion.messages[0].content)

    def call_tool(name: str, schema_digest: str, arguments: dict) -> dict:
        supervisor.send(RunnerMessage(tool_request={
            "request_id": str(uuid.uuid4()), "invocation_id": invocation, "tool_name": name,
            "schema_digest": schema_digest, "arguments": json.dumps(arguments).encode(),
        }))
        return json.loads(supervisor.receive("tool_response").tool_response.result_json)

    # A failing agent exits without a terminal message; the supervisor treats
    # the closed socket as a failed attempt.
    example_agent.run(call_model, call_tool)
    supervisor.send(RunnerMessage(finished={"outcome": RUN_OUTCOME_SUCCEEDED}))
    supervisor.receive("finished")


def main() -> int:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(SOCKET_PATH)
        serve(connection)
    return 0


if __name__ == "__main__":
    sys.exit(main())
