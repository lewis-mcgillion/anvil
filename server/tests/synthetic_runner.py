"""Synthetic runner for the cancellation drill: the example agent, outside a container.

The supervisor starts this in place of `docker run` (see
test_postgres_failure_drills.py), as its own process group, exactly as it
would start the container. It speaks the real runner protocol over the
supervisor socket: hello, config, then the example agent's first model call,
which the supervisor serves from the recording. The model asks for a tool,
and the runner runs that step as a child process that never finishes, so the
runner is blocked waiting on it when the job is cancelled.

Usage: synthetic_runner.py [--cidfile=IGNORED] SOCKET_DIRECTORY READY_FILE

READY_FILE receives the runner's and the tool's process IDs once both are
waiting. The supervisor inserts `--cidfile=` after the first two arguments,
as it does for `docker run`; there is no container, so it is ignored.
"""

import json
import os
import socket
import subprocess
import sys
import uuid
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(REPOSITORY / "server"), str(REPOSITORY / "deploy/containers/runner")]

import example_agent  # noqa: E402
from runner import RUNNER_VERSION, Supervisor  # noqa: E402
from anvil_server.runner_pb2 import RunnerMessage  # noqa: E402


def main(arguments: list[str]) -> int:
    socket_directory, ready = [argument for argument in arguments if not argument.startswith("--cidfile=")]
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(str(Path(socket_directory) / "supervisor.sock"))
        supervisor = Supervisor(connection)
        supervisor.send(RunnerMessage(hello={
            "protocol_version": "1", "runner_version": RUNNER_VERSION,
            "adapter": example_agent.ADAPTER, "adapter_version": example_agent.ADAPTER_VERSION,
        }))
        config = supervisor.receive("config").config
        invocation = json.loads(config.fixtures_manifest)["fixtures"][0]["path"][0]
        request = example_agent.model_request([{"role": "user", "content": {"text": "Is SKU ABC-123 in stock?"}}])
        supervisor.send(RunnerMessage(model_request={
            "request_id": str(uuid.uuid4()), "invocation_id": invocation,
            "model": request["model"], "tools": request["tools"],
            "messages": [{"role": message["role"], "content": json.dumps(message["content"]).encode()}
                         for message in request["messages"]],
            "system_instruction": request["system_instruction"],
            "generation": request["generation"],
        }))
        completion = supervisor.receive("model_response").model_response.completion
        response = json.loads(completion.messages[0].content)
        tool = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        staged = Path(ready).with_suffix(".tmp")
        staged.write_text(json.dumps({"runner_pid": os.getpid(), "tool_pid": tool.pid,
                                      "model_response": response}))
        staged.rename(ready)
        tool.wait()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
