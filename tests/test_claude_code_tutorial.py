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

Isolation: the script gets no inherited environment and a fresh ``HOME`` and
``TMPDIR``, and the example's ``claude-standin`` runs ``claude`` with a clean
environment, a fresh ``HOME`` and ``CLAUDE_CONFIG_DIR``, a dummy key,
``CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`` and its proxy pinned to loopback.
Without ``claude``, proxy variables point at a local proxy that refuses and
records every request. Every run of ``claude``, ``--version`` included, is
:func:`confined` to a network namespace with only loopback, where proxied
requests, DNS lookups and connections to any other address are all recorded;
any recorded attempt fails the test, and a ``claude`` that cannot be confined
fails it too.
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
import tempfile
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TUTORIAL = ROOT / "docs" / "tutorials" / "claude-code-regression.md"
GOLDEN = ROOT / "server" / "tests" / "claude_eval" / "golden"
RECORDER = ROOT / "adapters" / "claude-code"
STANDIN = ROOT / "examples" / "claude-code-regression" / "claude-standin"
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


class DnsCatcher:
    """Records the names looked up through a resolver on loopback (UDP port 53, inside the namespace)."""

    def __init__(self) -> None:
        self.names: list[str] = []
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._socket.bind(("0.0.0.0", 53))
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                packet = self._socket.recv(4096)
            except OSError:
                return
            labels, at = [], 12
            while at < len(packet) and packet[at]:
                labels.append(packet[at + 1:at + 1 + packet[at]].decode(errors="replace"))
                at += 1 + packet[at]
            self.names.append(".".join(labels))


UNSHARE = shutil.which("unshare", path="/usr/bin:/bin")
IP = shutil.which("ip", path="/usr/sbin:/sbin:/usr/bin:/bin")


def confinement_unavailable() -> str | None:
    """Why commands cannot run here in a network namespace with only loopback, or None if they can."""
    if not UNSHARE or not IP:
        return "`unshare` (util-linux) and `ip` (iproute2) are needed"
    probe = subprocess.run([UNSHARE, "-rn", IP, "link", "set", "lo", "up"], capture_output=True, text=True,
                           env={"PATH": "/usr/bin:/bin"}, stdin=subprocess.DEVNULL)
    if probe.returncode:
        return f"`unshare -rn` failed (unprivileged user namespaces disabled?): {probe.stderr.strip()}"
    return None


def no_route_count() -> int:
    """Packets this network namespace could not route: in one with only loopback, every non-local attempt."""
    snmp = Path("/proc/net/snmp").read_text().splitlines()
    ip = dict(zip(snmp[0].split()[1:], snmp[1].split()[1:]))
    total = int(ip["OutNoRoutes"])
    snmp6 = Path("/proc/net/snmp6")
    if snmp6.exists():
        total += int(dict(line.split() for line in snmp6.read_text().splitlines() if line.strip())["Ip6OutNoRoutes"])
    return total


def confined(command: list[str], env: dict[str, str], cwd: Path, timeout: int = TIMEOUT
             ) -> tuple[subprocess.CompletedProcess, list[str]]:
    """Run ``command`` with ``env`` only, in a new network namespace that has only loopback.

    Proxy variables (and ``STANDIN_PROXY``) point at a refusing, recording proxy in
    the namespace. Returns the result and every non-local network attempt: proxied
    requests, DNS lookups through a loopback resolver, and connections or datagrams
    to any other address (which have no route there). Fails the test if the command
    could not be confined.
    """
    why = confinement_unavailable()
    if why:
        pytest.fail(f"cannot confine {command[0]} to loopback, and it must not run unconfined: {why}")
    with tempfile.TemporaryDirectory() as scratch:
        report = Path(scratch) / "report.json"
        done = subprocess.run([UNSHARE, "-rn", sys.executable, __file__, "--confined", str(report), "--", *command],
                              cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
        if not report.exists():
            pytest.fail(f"cannot confine {command[0]} to loopback: {done.stderr[-2000:]}")
        found = json.loads(report.read_text())
    leaks = [f"proxy: {line}" for line in found["proxied"]] + [f"dns: {name}" for name in found["dns"]]
    if found["no_route"]:
        leaks.append(f"{found['no_route']} attempt(s) to non-local addresses, refused by the namespace")
    return done, leaks


def _confined_main(report: str, command: list[str]) -> int:
    """Inside ``unshare -rn``: bring loopback up, run ``command`` and write what it tried to reach."""
    subprocess.run([IP, "link", "set", "lo", "up"], check=True)
    proxy, dns = RefusingProxy(), DnsCatcher()
    env = dict(os.environ, STANDIN_PROXY=proxy.url, NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
    env |= {name: proxy.url for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")}
    before = no_route_count()
    code = subprocess.run(command, env=env).returncode
    Path(report).write_text(json.dumps(
        {"proxied": proxy.attempts, "dns": dns.names, "no_route": no_route_count() - before}))
    return code


def run_tutorial(tmp_path: Path, tags: set[str | None], claude: str | None = None
                 ) -> tuple[subprocess.CompletedProcess, Path, list[str]]:
    """Run the blocks tagged ``tags`` from the repository root; return the result, the demo repo and network attempts.

    With ``claude`` the blocks run :func:`confined`, so every attempt to reach a
    non-local host is caught; without it, only proxied requests are.
    """
    script = "set -euo pipefail\n" + "".join(body for tag, body in blocks() if tag in tags)
    home, tmp = tmp_path / "home", tmp_path / "tmp"
    home.mkdir()
    tmp.mkdir()
    path = [str(Path(sys.executable).parent), *([str(Path(claude).parent)] if claude else []), "/usr/bin", "/bin"]
    env = {
        "PATH": os.pathsep.join(path), "HOME": str(home), "TMPDIR": str(tmp), "LANG": "C.UTF-8",
        "PYTHONPATH": os.pathsep.join([str(ROOT / "server"), str(ROOT / "sdk" / "python")]),
        "PYTHONDONTWRITEBYTECODE": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Tutorial", "GIT_AUTHOR_EMAIL": "tutorial@example.invalid",
        "GIT_COMMITTER_NAME": "Tutorial", "GIT_COMMITTER_EMAIL": "tutorial@example.invalid",
    }
    proxy = None
    try:
        if claude:
            done, attempts = confined(["bash", "-c", script], env, cwd=ROOT)
        else:
            proxy = RefusingProxy()
            env |= {"HTTPS_PROXY": proxy.url, "HTTP_PROXY": proxy.url, "NO_PROXY": "127.0.0.1,localhost"}
            done = subprocess.run(["bash", "-c", script], cwd=ROOT, env=env, capture_output=True, text=True,
                                  timeout=TIMEOUT, stdin=subprocess.DEVNULL)
            attempts = proxy.attempts
    finally:
        if proxy:
            proxy.close()
        for pid_file in tmp.glob("*/stock-notes/.standin/pid"):
            try:
                os.kill(int(pid_file.read_text()), signal.SIGTERM)
            except ProcessLookupError:
                pass
    [demo] = tmp.glob("*/stock-notes")
    return done, demo, attempts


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


def claude_version(binary: str, workdir: Path) -> str:
    """The version ``binary`` reports, asked through ``claude-standin`` and :func:`confined`, like every other run."""
    (workdir / ".standin").mkdir(parents=True)
    shutil.copy(STANDIN, workdir / "claude-standin")
    (workdir / ".standin" / "url").write_text("http://127.0.0.1:9")
    done, leaks = confined(["./claude-standin", "--version"], {"PATH": f"{Path(binary).parent}:/usr/bin:/bin"},
                           cwd=workdir, timeout=60)
    if leaks:
        pytest.fail(f"isolation failure: `claude --version` tried to reach non-local hosts {leaks}")
    match = re.match(r"(\d+\.\d+\.\d+)", done.stdout.strip())
    return match.group(1) if match else done.stdout.strip()


def require_claude(workdir: Path) -> str:
    """The supported ``claude`` to run; skip only if there is none, and fail if it cannot be confined."""
    from anvil_server.claude_eval import SUPPORTED_CLAUDE_CODE

    binary = os.environ.get("ANVIL_CLAUDE_CLI") or shutil.which("claude")
    if not binary:
        pytest.skip("claude CLI not found (set ANVIL_CLAUDE_CLI or put claude on PATH)")
    why = confinement_unavailable()
    if why:
        pytest.fail(f"claude is installed ({binary}) but cannot be confined to loopback, and the tutorial's "
                    f"Claude Code steps never run unconfined: {why}")
    installed = claude_version(binary, workdir)
    if installed != SUPPORTED_CLAUDE_CODE:
        pytest.skip(f"unsupported Claude Code version {installed}; the tutorial needs {SUPPORTED_CLAUDE_CODE}")
    return binary


@pytest.fixture(scope="module")
def claude_cli(tmp_path_factory) -> str:
    return require_claude(tmp_path_factory.mktemp("version-check"))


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



def fake_claude(directory: Path, body: str) -> Path:
    """A ``claude`` that runs ``body``, writes what it saw to ``directory/seen``, and prints a version."""
    directory.mkdir(parents=True, exist_ok=True)
    seen = directory / "seen"
    binary = directory / "claude"
    binary.write_text(f"""#!/bin/bash
{{ env; echo "NETNS=$(readlink /proc/self/ns/net)"; echo "IFACES=$(tail -n +3 /proc/net/dev | cut -d: -f1 | tr -d ' ' | tr '\\n' ' ')"; }} > {seen}
{body}
echo "2.1.351 (Claude Code)"
""")
    binary.chmod(0o755)
    return binary


def seen_env(binary: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in (binary.parent / "seen").read_text().splitlines() if "=" in line)


def needs_confinement() -> None:
    why = confinement_unavailable()
    if why:
        pytest.skip(f"cannot test confinement here: {why}")


def test_claude_standin_pins_the_proxy_to_loopback(tmp_path):
    """Your own proxy, and its credentials, never reach Claude Code: the proxy is pinned to loopback."""
    binary = fake_claude(tmp_path / "bin", "")
    example = tmp_path / "example"
    (example / ".standin").mkdir(parents=True)
    shutil.copy(STANDIN, example / "claude-standin")
    (example / ".standin" / "url").write_text("http://127.0.0.1:9")
    bait = "http://user:secret@proxy.example.invalid:3128"
    base = {"PATH": f"{binary.parent}:/usr/bin:/bin", "HOME": str(tmp_path), "ANTHROPIC_API_KEY": "real-key"}
    base |= {name: bait for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY")}

    def run(**extra: str) -> subprocess.CompletedProcess:
        return subprocess.run([str(example / "claude-standin"), "--version"], capture_output=True, text=True,
                              env=base | extra, stdin=subprocess.DEVNULL)

    assert run().returncode == 0
    seen = seen_env(binary)
    assert "secret" not in (binary.parent / "seen").read_text()
    assert {seen[name] for name in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")} == {"http://127.0.0.1:9"}
    assert seen["NO_PROXY"] == seen["no_proxy"] == "127.0.0.1,localhost"
    assert seen["ANTHROPIC_API_KEY"] == "standin-dummy-key"
    assert seen["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"

    # The test's recording proxy overrides the pin, and only a loopback proxy is accepted.
    assert run(STANDIN_PROXY="http://127.0.0.1:4242").returncode == 0
    assert {seen_env(binary)[name] for name in ("HTTPS_PROXY", "HTTP_PROXY")} == {"http://127.0.0.1:4242"}
    refused = run(STANDIN_PROXY=bait)
    assert refused.returncode != 0 and "STANDIN_PROXY" in refused.stderr


def test_confinement_reports_direct_connections(tmp_path):
    """A connection that bypasses every proxy, and a DNS lookup, are reported, so they fail the test."""
    needs_confinement()
    script = ("(exec 3<>/dev/tcp/192.0.2.1/443) 2>/dev/null || true\n"
              f"{sys.executable} -c \"import socket; socket.socket(socket.AF_INET, socket.SOCK_DGRAM)"
              ".sendto(bytes.fromhex('abcd01000001000000000000') + b'\\\\x04leak\\\\x07example\\\\x00\\\\x00\\\\x01\\\\x00\\\\x01',"
              " ('127.0.0.53', 53))\"\n")
    done, leaks = confined(["bash", "-c", script], {"PATH": "/usr/bin:/bin"}, cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    assert any("non-local" in leak for leak in leaks), leaks
    assert "dns: leak.example" in leaks, leaks

    done, leaks = confined(["bash", "-c", "true"], {"PATH": "/usr/bin:/bin"}, cwd=tmp_path)
    assert done.returncode == 0 and leaks == []


def test_the_version_check_runs_claude_isolated_and_confined(tmp_path):
    needs_confinement()
    binary = fake_claude(tmp_path / "bin", "")
    assert claude_version(str(binary), tmp_path / "check") == "2.1.351"
    seen = seen_env(binary)
    assert seen["NETNS"] != os.readlink("/proc/self/ns/net") and seen["IFACES"].split() == ["lo"]
    assert seen["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert seen["ANTHROPIC_API_KEY"] == "standin-dummy-key"
    assert seen["HOME"].startswith(str(tmp_path)) and seen["CLAUDE_CONFIG_DIR"].startswith(str(tmp_path))
    assert seen["HTTPS_PROXY"].startswith("http://127.0.0.1:") and seen["HTTPS_PROXY"] != "http://127.0.0.1:9"

    # A direct connection during the version check fails the test.
    leaky = fake_claude(tmp_path / "leaky", "(exec 3<>/dev/tcp/192.0.2.1/443) 2>/dev/null || true")
    with pytest.raises(pytest.fail.Exception, match="non-local"):
        claude_version(str(leaky), tmp_path / "leaky-check")


def test_installed_claude_that_cannot_be_confined_fails_rather_than_skips(tmp_path, monkeypatch):
    binary = fake_claude(tmp_path / "bin", "")
    monkeypatch.setenv("ANVIL_CLAUDE_CLI", str(binary))
    monkeypatch.setattr(sys.modules[__name__], "confinement_unavailable", lambda: "no user namespaces")
    with pytest.raises(pytest.fail.Exception, match="cannot be confined"):
        require_claude(tmp_path)
    monkeypatch.setenv("ANVIL_CLAUDE_CLI", "")
    monkeypatch.setenv("PATH", "/nonexistent")
    with pytest.raises(pytest.skip.Exception, match="not found"):
        require_claude(tmp_path)


if __name__ == "__main__" and sys.argv[1:2] == ["--confined"]:
    sys.exit(_confined_main(sys.argv[2], sys.argv[4:]))
