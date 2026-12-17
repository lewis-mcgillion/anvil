"""docs/tutorials/claude-code-regression.md runs as written (ANVIL-091).

The tutorial's commands are its ```` ```sh ```` blocks, and these tests run
them, in order, as one ``bash`` script with ``set -euo pipefail``, so the page
and the test cannot drift apart. A block tagged ``setup`` (creating ``.venv``)
is not run: ``scripts/verify.sh`` has already done it. A block tagged
``needs-claude`` runs Claude Code.

- :func:`test_the_tutorial_records_exports_and_commits_the_case` runs every
  untagged block, without ``claude`` on ``PATH``, so it runs in CI: the failed
  and corrected sessions are recorded, the case is exported and committed, and
  the export equals the golden export of the same session.
- :func:`test_the_committed_case_fails_then_passes_in_claude_code` runs every
  block, with the real CLI against the example's scripted stand-in model on
  127.0.0.1. It skips only when ``claude`` (``PATH`` or ``ANVIL_CLAUDE_CLI``) is
  missing or is not :data:`anvil_server.claude_eval.SUPPORTED_CLAUDE_CODE`.

Isolation: the script gets no inherited environment, a fresh ``HOME`` and
``TMPDIR``, and the example's ``claude-standin`` runs ``claude`` with a clean
environment, a fresh ``HOME`` and ``CLAUDE_CONFIG_DIR``, a dummy key and
``CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1``. ``HTTPS_PROXY`` and
``HTTP_PROXY`` point at a local proxy that refuses and records every request;
any recorded attempt fails the test.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TUTORIAL = ROOT / "docs" / "tutorials" / "claude-code-regression.md"
GOLDEN = ROOT / "server" / "tests" / "claude_eval" / "golden"
RECORDER = ROOT / "adapters" / "claude-code"
TIMEOUT = 900
_BLOCK = re.compile(r"^```(\w+)(?: ([\w-]+))?\n(.*?)^```$", re.M | re.S)


def blocks(language: str = "sh") -> list[tuple[str | None, str]]:
    """The tutorial's fenced blocks in ``language``, as (tag, body)."""
    return [(tag or None, body) for lang, tag, body in _BLOCK.findall(TUTORIAL.read_text()) if lang == language]


class RefusingProxy:
    """An HTTP(S) proxy on 127.0.0.1 that records and refuses every request."""

    def __init__(self) -> None:
        self.attempts: list[str] = []
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._socket.getsockname()[1]}"
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self) -> None:
        self._socket.close()

    def _serve(self) -> None:
        while True:
            try:
                conn, _ = self._socket.accept()
            except OSError:
                return
            with conn:
                conn.settimeout(5)
                try:
                    self.attempts.append(conn.recv(4096).split(b"\r\n", 1)[0].decode(errors="replace"))
                    conn.sendall(b"HTTP/1.1 403 Forbidden\r\ncontent-length: 0\r\n\r\n")
                except OSError:
                    pass


def run_tutorial(tmp_path: Path, tags: set[str | None], claude: str | None = None
                 ) -> tuple[subprocess.CompletedProcess, Path, list[str]]:
    """Run the blocks tagged ``tags`` from the repository root; return the result, the demo repo and proxy attempts."""
    script = "set -euo pipefail\n" + "".join(body for tag, body in blocks() if tag in tags)
    home, tmp = tmp_path / "home", tmp_path / "tmp"
    home.mkdir()
    tmp.mkdir()
    path = [str(Path(sys.executable).parent), *([str(Path(claude).parent)] if claude else []), "/usr/bin", "/bin"]
    proxy = RefusingProxy()
    env = {
        "PATH": os.pathsep.join(path), "HOME": str(home), "TMPDIR": str(tmp), "LANG": "C.UTF-8",
        "PYTHONPATH": os.pathsep.join([str(ROOT / "server"), str(ROOT / "sdk" / "python")]),
        "PYTHONDONTWRITEBYTECODE": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Tutorial", "GIT_AUTHOR_EMAIL": "tutorial@example.invalid",
        "GIT_COMMITTER_NAME": "Tutorial", "GIT_COMMITTER_EMAIL": "tutorial@example.invalid",
        "HTTPS_PROXY": proxy.url, "HTTP_PROXY": proxy.url, "NO_PROXY": "127.0.0.1,localhost",
    }
    try:
        done = subprocess.run(["bash", "-c", script], cwd=ROOT, env=env, capture_output=True, text=True,
                              timeout=TIMEOUT, stdin=subprocess.DEVNULL)
    finally:
        proxy.close()
        for pid_file in tmp.glob("*/stock-notes/.standin/pid"):
            try:
                os.kill(int(pid_file.read_text()), signal.SIGTERM)
            except ProcessLookupError:
                pass
    [demo] = tmp.glob("*/stock-notes")
    return done, demo, proxy.attempts


def git(demo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(demo), *args], capture_output=True, text=True, check=True,
                          env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": os.devnull,
                               "GIT_CONFIG_NOSYSTEM": "1"}).stdout


def printed_json(stdout: str) -> list[object]:
    found = []
    for line in stdout.splitlines():
        try:
            found.append(json.loads(line))
        except ValueError:
            pass
    return found


def test_the_tutorial_is_indexed_and_its_commands_are_tagged():
    assert "tutorials/claude-code-regression.md" in (ROOT / "docs" / "README.md").read_text()
    commands = blocks()
    tags = [tag for tag, _ in commands]
    assert set(tags) == {None, "setup", "needs-claude"}
    # CI runs every untagged block: none may wait for a block that needs Claude Code.
    assert tags.index("needs-claude") > max(i for i, tag in enumerate(tags) if tag is None)
    for tag, body in commands:
        # Claude Code runs only through claude-standin, isolated, against the stand-in.
        assert not re.search(r"(?:^|[\s;&|(])claude\s", body), body
        assert ("claude-standin" in body) == (tag == "needs-claude"), body
        assert "--allow-real-servers" not in body
    assert os.access(ROOT / "examples" / "claude-code-regression" / "claude-standin", os.X_OK)


def test_the_recorder_package_versions_agree():
    plugin = json.loads((RECORDER / "plugin" / ".claude-plugin" / "plugin.json").read_text())
    [entry] = json.loads((RECORDER / ".claude-plugin" / "marketplace.json").read_text())["plugins"]
    init = (RECORDER / "plugin" / "src" / "anvil_claude_code" / "__init__.py").read_text()
    pyproject = (RECORDER / "pyproject.toml").read_text()
    assert entry["name"] == plugin["name"] == "anvil-recorder"
    assert entry["version"] == plugin["version"]
    assert f'PLUGIN_VERSION = "{plugin["version"]}"' in init
    assert f'\nversion = "{plugin["version"]}"\n' in pyproject


def test_the_tutorial_records_exports_and_commits_the_case(tmp_path):
    done, demo, attempts = run_tutorial(tmp_path, {None})
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
    assert not attempts, f"the tutorial tried to reach non-local hosts: {attempts}"

    # The failed and corrected sessions print what the tutorial says they print.
    printed = printed_json(done.stdout)
    shown = [json.loads(body) for _, body in blocks("json")]
    assert len(shown) == 2 and all(output in printed for output in shown), done.stdout
    assert "mcp__inventory__lookup" not in shown[0]["tool_calls"]
    assert shown[1]["tool_calls"][0] == "mcp__inventory__lookup"

    # The case is the golden export of the same session, under the tutorial's case
    # name: only the run ID and the recording's manifest digest differ.
    evals = demo / "plugin" / "evals"
    provenance = json.loads((evals / "stock-check" / "anvil-export.json").read_text())
    golden = json.loads((GOLDEN / "recorded-session" / "anvil-export.json").read_text())
    volatile = {"run_id", "recording_manifest_sha256"}
    assert {k: v for k, v in provenance.items() if k not in volatile} == {
        k: v for k, v in golden.items() if k not in volatile}
    for name in ("case.yaml", "scaffold.sh"):
        expected = (GOLDEN / "recorded-session" / name).read_text().replace(
            "name: 'recorded-session'", "name: 'stock-check'").replace(golden["run_id"], provenance["run_id"])
        assert (evals / "stock-check" / name).read_text() == expected, name
    for name in ("lookup.md", "_tools.json"):
        assert (evals / "mocks" / "inventory" / name).read_bytes() == (GOLDEN / "mocks" / "inventory" / name).read_bytes()

    # The case and the recording are committed; the fix is not, yet.
    assert git(demo, "log", "--format=%s").splitlines() == [
        "Add the stock-check regression case", "stock-notes plugin 0.1.0"]
    committed = git(demo, "ls-files").split()
    assert {"recordings/stock-check.anvil", "plugin/evals/stock-check/case.yaml",
            "plugin/evals/mocks/inventory/lookup.md"} <= set(committed)
    assert git(demo, "status", "--porcelain").split() == ["M", "plugin/skills/stock-notes/SKILL.md"]


@pytest.fixture(scope="module")
def claude_cli(tmp_path_factory) -> str:
    from anvil_server.claude_eval import SUPPORTED_CLAUDE_CODE

    binary = os.environ.get("ANVIL_CLAUDE_CLI") or shutil.which("claude")
    if not binary:
        pytest.skip("claude CLI not found (set ANVIL_CLAUDE_CLI or put claude on PATH)")
    home = tmp_path_factory.mktemp("version-home")
    out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
                         env={"PATH": "/usr/bin:/bin", "HOME": str(home), "CLAUDE_CONFIG_DIR": str(home)}).stdout
    match = re.match(r"(\d+\.\d+\.\d+)", out.strip())
    installed = match.group(1) if match else out.strip()
    if installed != SUPPORTED_CLAUDE_CODE:
        pytest.skip(f"unsupported Claude Code version {installed}; the tutorial needs {SUPPORTED_CLAUDE_CODE}")
    return binary


def only_run(report: dict) -> dict:
    [case] = report["cases"]
    [run] = case["arms"]["with"]
    return run


def test_the_committed_case_fails_then_passes_in_claude_code(claude_cli, tmp_path):
    done, demo, attempts = run_tutorial(tmp_path, {None, "needs-claude"}, claude_cli)
    assert not attempts, f"isolation failure: claude tried to reach non-local hosts {attempts}"
    assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]

    # Without the fix the case fails: the agent made no lookup call.
    assert "claude plugin eval exited 1" in done.stdout
    before = json.loads((demo.parent / "before.json").read_text())
    run = only_run(before)
    assert before["aggregates"]["casesPassed"] == 0
    assert run["error"] is None and not run.get("aborted")
    failed = {grader["name"] for grader in run["graders"] if not grader["passed"]}
    assert failed == {"call-1-mcp__inventory__lookup", "count-mcp__inventory__lookup", "order-1", "recorded-calls"}

    # With the fix it passes, with the lookup answered by the recorded mock.
    after = json.loads((demo.parent / "after.json").read_text())
    run = only_run(after)
    assert after["aggregates"]["casesPassed"] == 1
    assert run["error"] is None and not run.get("aborted") and run["graders"]
    assert all(grader["passed"] for grader in run["graders"])
    assert run["mocks"]["calls"]["total"] == 1 and run["mocks"]["calls"]["unmocked"] == []

    # The fix is committed on top of the case, and the stand-in is stopped.
    assert git(demo, "log", "--format=%s").splitlines() == [
        "stock-notes: look up stock before writing the summary",
        "Add the stock-check regression case", "stock-notes plugin 0.1.0"]
    assert git(demo, "status", "--porcelain") == ""
    assert not (demo / ".standin").exists()
