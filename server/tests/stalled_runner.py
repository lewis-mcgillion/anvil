"""A runner that stalls mid-session, holding its supervisor connection open.

test_runner_cancellation.py starts this where `docker run` would start the
runner container, through the real `supervise_container`, so it runs in its own
process group exactly as the container client would. It speaks the runner
protocol: hello, then it waits for its config. Then it starts a child process
standing in for a tool call that never finishes, and blocks on it with its
supervisor connection still open. Only killing it ends the session.

Usage: stalled_runner.py [--cidfile=IGNORED] SOCKET_DIRECTORY READY_FILE

READY_FILE receives the runner's and the child's process IDs once both are
waiting. The supervisor inserts `--cidfile=` as it does for `docker run`;
there is no container, so it is ignored.
"""

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

# The supervisor starts the runner with only PATH in its environment.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from anvil_server.runner_pb2 import RunnerMessage, SupervisorMessage  # noqa: E402


def receive(connection: socket.socket) -> SupervisorMessage:
    def exactly(size: int) -> bytes:
        data = b""
        while len(data) < size:
            chunk = connection.recv(size - len(data))
            if not chunk:
                raise EOFError("supervisor closed the connection")
            data += chunk
        return data

    return SupervisorMessage.FromString(exactly(int.from_bytes(exactly(4), "big")))


def main(arguments: list[str]) -> int:
    socket_directory, ready = [argument for argument in arguments if not argument.startswith("--cidfile=")]
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.connect(str(Path(socket_directory) / "supervisor.sock"))
        hello = RunnerMessage(hello={"protocol_version": "1", "runner_version": "stalled",
                                     "adapter": "google-adk", "adapter_version": "0.1.0"})
        frame = hello.SerializeToString()
        connection.sendall(len(frame).to_bytes(4, "big") + frame)
        if receive(connection).WhichOneof("message") != "config":
            return 1
        tool = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        staged = Path(ready).with_suffix(".tmp")
        staged.write_text(json.dumps({"runner_pid": os.getpid(), "tool_pid": tool.pid}))
        staged.rename(ready)
        tool.wait()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
