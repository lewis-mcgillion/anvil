"""Black-box tests of the recorder plugin inside each verified ``claude`` CLI.

Each test installs the plugin from a local marketplace copied into a fresh
``CLAUDE_CONFIG_DIR``, then runs a scripted session: the model endpoint is a
scripted Messages server on 127.0.0.1 that asks for the built-in Write, Edit
and Bash tools in turn, and Anvil is a local capture endpoint on 127.0.0.1
(``local_anvil.LocalAnvil``) built on the server's own policy and sealing.

Isolation: no inherited environment, a fresh HOME and CLAUDE_CONFIG_DIR, a
dummy model key, ``CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`` and an HTTP(S)
proxy that records and refuses every request. Any recorded attempt to reach a
non-local host fails the test. Every test runs once per version in
``VERIFIED_CLAUDE_CODE``, against an installed binary of that version found in
``ANVIL_CLAUDE_CLIS`` (paths separated by ``os.pathsep``), ``ANVIL_CLAUDE_CLI``
(one path) or as ``claude`` on ``PATH``. A version runs only when installed, and
skips otherwise.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from anvil_claude_code import VERIFIED_CLAUDE_CODE
from local_anvil import PROJECT, LocalAnvil
from local_runs import assert_same_run, private, read
from scripted_model import FINAL_TEXT, RefusingProxy, ScriptedModel

PACKAGE = Path(__file__).resolve().parents[1]
REPO = PACKAGE.parents[1]
PLUGIN = "anvil-recorder@anvil"
MODEL = "claude-sonnet-4-5"
RUN_TIMEOUT = 180
UPLOAD_TIMEOUT = 60
TOOLS = "Write,Edit,Bash"


def canaries(api_key: str) -> dict[str, str]:
    """Credential-shaped values, assembled here so no literal sits in the repository."""
    return {
        "github": "gh" + "p_" + "C4n4ry" * 6,
        "aws": "AK" + "IA" + "CANARYCANARY0346",
        "password": "hunter2-" + "canary-346",
        "url_password": "url-" + "canary-0346",
        "bare_github": "gh" + "o_" + "B4reC4n4ry" * 3,
        "anvil_key": api_key,
        **named_canaries(),
    }


def named_canaries() -> dict[str, str]:
    """Credentials only their name identifies, as config files and env dumps hold them."""
    return {
        "DB_PASSWORD": "hunter2" + "canaryXYZ",
        "AWS_SECRET_ACCESS_KEY": "wJalrXUtnFEMI" + "K7MDENGbPxRfiCYcanary",
        "client_secret": "client" + "Canary456",
        "GITHUB_TOKEN": "plain" + "CanaryToken789",
        "json_password": "json" + "Canary123",
    }


def named_lines(values: dict[str, str]) -> str:
    return (f"DB_PASSWORD={values['DB_PASSWORD']}\n"
            f"AWS_SECRET_ACCESS_KEY={values['AWS_SECRET_ACCESS_KEY']}\n"
            f"client_secret: {values['client_secret']}\n"
            f"GITHUB_TOKEN={values['GITHUB_TOKEN']}\n"
            f'{{"password": "{values["json_password"]}"}}\n')


def secrets_file(values: dict[str, str]) -> str:
    return (f"GITHUB_TOKEN={values['github']}\n"
            f"aws_access_key_id = {values['aws']}\n"
            f"db_password={values['password']}\n"
            f"mirror = https://deploy:{values['url_password']}@git.example.invalid/repo.git\n"
            f"{values['bare_github']}\n" + named_lines(values))


def steps(work: Path) -> list[tuple[str, dict]]:
    """Write a config holding named credentials, edit it, then read secrets and change files from Bash."""
    notes = str(work / "notes.txt")
    return [
        ("Write", {"file_path": notes, "content": "hello\n" + named_lines(named_canaries())}),
        ("Edit", {"file_path": notes, "old_string": "hello", "new_string": "hello world"}),
        ("Bash", {"command": "cat secrets.env; printenv ANVIL_API_KEY; printf 'generated\\n' > build.txt;"
                             " printf 'from bash\\n' >> notes.txt",
                  "description": "read secrets and build"}),
    ]


def _proxy_target(request_line: str) -> str:
    parts = request_line.split()
    target = parts[1] if len(parts) > 1 else request_line
    match = re.match(r"(?:[a-z]+://)?([^/]+)", target)
    return match.group(1) if match else target


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Sandbox:
    """Fresh directories, a scripted model, a refusing proxy and Anvil config."""

    def __init__(self, root: Path, binary: str, anvil_url: str | None, api_key: str,
                 recorder_dir: Path | None = None) -> None:
        self.root, self.binary, self.recorder_dir = root, binary, recorder_dir
        self.home, self.config, self.work = root / "home", root / "config", root / "work"
        for path in (self.home, self.config, self.work):
            path.mkdir(parents=True)
        self.anvil_url, self.api_key = anvil_url, api_key
        self.secrets = canaries(api_key)
        (self.work / "secrets.env").write_text(secrets_file(self.secrets))
        (self.work / "README.md").write_text("scratch project\n")
        self.model, self.proxy = ScriptedModel(steps(self.work)), RefusingProxy()

    def __enter__(self) -> "Sandbox":
        self.model.__enter__()
        self.proxy.__enter__()
        return self

    def __exit__(self, *exc) -> None:
        self.proxy.__exit__(*exc)
        self.model.__exit__(*exc)

    def env(self) -> dict[str, str]:
        return {
            "PATH": os.pathsep.join(p for p in ("/usr/local/bin", "/usr/bin", "/bin") if Path(p).is_dir()),
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": str(self.config),
            "TMPDIR": str(self.root),
            "LANG": "C.UTF-8",
            "ANTHROPIC_BASE_URL": self.model.url,
            "ANTHROPIC_API_KEY": "scripted-dummy-key",
            "HTTPS_PROXY": self.proxy.url,
            "HTTP_PROXY": self.proxy.url,
            "NO_PROXY": "127.0.0.1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_AUTOUPDATER": "1",
            # The interpreter the recorder's hooks use, and its configuration:
            # an Anvil server, a local recorder folder, or both.
            "ANVIL_RECORDER_PYTHON": sys.executable,
            "PYTHONPATH": str(REPO / "sdk" / "python"),
            **({"ANVIL_URL": self.anvil_url, "ANVIL_API_KEY": self.api_key, "ANVIL_PROJECT_ID": PROJECT}
               if self.anvil_url is not None else {}),
            **({"ANVIL_RECORDER_DIR": str(self.recorder_dir)} if self.recorder_dir is not None else {}),
        }

    def claude(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run([self.binary, *args], cwd=cwd or self.root, env=self.env(),
                              capture_output=True, text=True, timeout=RUN_TIMEOUT,
                              stdin=subprocess.DEVNULL)

    def conversation(self, *prompts: str, env: dict[str, str] | None = None) -> tuple[int, list[list[dict]]]:
        """One session that takes ``prompts`` in turn, each sent once the last has its result.

        Claude Code reads user messages from stdin as stream-json, so this is
        one session (one ``SessionStart`` and ``SessionEnd``), as typing the
        prompts one after another would be.
        """
        with open(self.root / "conversation.stderr", "w") as stderr:
            process = subprocess.Popen(
                [self.binary, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
                 "--verbose", "--model", MODEL, "--allowedTools", TOOLS],
                cwd=self.work, env=env or self.env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=stderr, text=True)
            lines: queue.Queue = queue.Queue()
            threading.Thread(target=lambda: [lines.put(line) for line in process.stdout] + [lines.put(None)],
                             daemon=True).start()
            turns: list[list[dict]] = []
            try:
                for text in prompts:
                    process.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": text}})
                                        + "\n")
                    process.stdin.flush()
                    turn: list[dict] = []
                    while not turn or turn[-1].get("type") != "result":
                        line = lines.get(timeout=RUN_TIMEOUT)
                        if line is None:
                            pytest.fail("claude exited mid-conversation: "
                                        + (self.root / "conversation.stderr").read_text()[-2000:])
                        if line.strip():
                            turn.append(json.loads(line))
                    turns.append(turn)
                process.stdin.close()
                return process.wait(timeout=RUN_TIMEOUT), turns
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()

    def install(self) -> None:
        """Add a local marketplace inside the config dir and install from it."""
        marketplace = self.config / "anvil-marketplace"
        shutil.copytree(PACKAGE / ".claude-plugin", marketplace / ".claude-plugin")
        shutil.copytree(PACKAGE / "plugin", marketplace / "plugin",
                        ignore=shutil.ignore_patterns("__pycache__"))
        for args in (("plugin", "validate", str(marketplace)),
                     ("plugin", "marketplace", "add", str(marketplace)), ("plugin", "install", PLUGIN)):
            done = self.claude(*args)
            assert done.returncode == 0, done.stdout + done.stderr

    def session(self, *extra: str, prompt: str = "go") -> tuple[subprocess.CompletedProcess, list[dict]]:
        done = self.claude("-p", "--output-format", "stream-json", "--verbose", "--model", MODEL,
                           "--allowedTools", TOOLS, *extra, "--", prompt, cwd=self.work)
        events = [json.loads(line) for line in done.stdout.splitlines() if line.strip()]
        return done, events

    def data(self) -> Path:
        return self.config / "plugins" / "data" / "anvil-recorder-anvil" / "recorder"

    def wait_result(self, count: int = 1) -> dict:
        """The newest of ``count`` session results, once all have been written."""
        deadline = time.monotonic() + UPLOAD_TIMEOUT
        while time.monotonic() < deadline:
            found = sorted((self.data() / "results").glob("*.json"),
                           key=lambda path: int(path.stem.rsplit(".", 1)[1]))
            if len(found) >= count:
                assert len(found) == count
                return json.loads(found[-1].read_text())
            time.sleep(0.1)
        pytest.fail(f"the recorder wrote no result within {UPLOAD_TIMEOUT} s")

    def behavior(self, done: subprocess.CompletedProcess, events: list[dict]) -> dict:
        """What Claude Code did, with this sandbox's paths and ids normalized away."""
        def clean(value):
            text = json.dumps(value).replace(str(self.root), "<root>")
            return json.loads(text)
        return {
            "exit": done.returncode,
            "result": events[-1].get("result") if events else None,
            "subtype": events[-1].get("subtype") if events else None,
            "messages": [clean(request["messages"]) for request in self.model.tool_requests()],
            "tools": [sorted(tool["name"] for tool in request["tools"])
                      for request in self.model.tool_requests()],
            "tree": {path.name: path.read_text() for path in sorted(self.work.iterdir())},
        }

    def assert_local_only(self) -> None:
        hosts = sorted({_proxy_target(line) for line in self.proxy.attempts})
        assert not hosts, f"isolation failure: claude tried to reach non-local hosts {hosts}"


def _version(binary: str, home: Path) -> str | None:
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=60,
                             env={"PATH": "/usr/bin:/bin", "HOME": str(home), "CLAUDE_CONFIG_DIR": str(home)},
                             stdin=subprocess.DEVNULL).stdout
    except OSError:
        return None
    match = re.match(r"(\d+\.\d+\.\d+)", out.strip())
    return match.group(1) if match else None


@pytest.fixture(scope="session")
def installed_clis(tmp_path_factory) -> dict[str, str]:
    """Installed ``claude`` binaries by version, from ``ANVIL_CLAUDE_CLIS``, ``ANVIL_CLAUDE_CLI``, then PATH."""
    candidates = [path for path in os.environ.get("ANVIL_CLAUDE_CLIS", "").split(os.pathsep) if path]
    if os.environ.get("ANVIL_CLAUDE_CLI"):
        candidates.append(os.environ["ANVIL_CLAUDE_CLI"])
    if shutil.which("claude"):
        candidates.append(shutil.which("claude"))
    found: dict[str, str] = {}
    for binary in candidates:
        version = _version(binary, tmp_path_factory.mktemp("version-home"))
        if version is not None:
            found.setdefault(version, binary)
    return found


@pytest.fixture(scope="module", params=VERIFIED_CLAUDE_CODE)
def claude_version(request, installed_clis) -> str:
    if request.param not in installed_clis:
        pytest.skip(f"Claude Code {request.param} is not installed (installed: "
                    f"{sorted(installed_clis) or 'none'}); set ANVIL_CLAUDE_CLIS or put claude on PATH")
    return request.param


@pytest.fixture(scope="module")
def claude_cli(claude_version, installed_clis) -> str:
    return installed_clis[claude_version]


def baseline(binary: str, root: Path, key: str) -> dict:
    """The same scripted session, with the same configuration, without the plugin."""
    with Sandbox(root, binary, f"http://127.0.0.1:{_closed_port()}/v1", key) as box:
        done, events = box.session()
    box.assert_local_only()
    assert done.returncode == 0, done.stderr[-2000:]
    assert not box.data().exists()
    return box.behavior(done, events)


def payloads(events: list[dict], kind: str) -> list[dict]:
    return [event["payload"] for event in events if event["type"] == kind]


def checkpoint(events: list[dict], label: str) -> list[dict]:
    return [p["state"] for p in payloads(events, "state.checkpoint") if p.get("label") == label]


def test_recording_a_scripted_session_produces_a_sealed_run_with_restore_data(claude_cli, claude_version,
                                                                             tmp_path):
    key = "anvil-test-capture-key-" + "0346"
    with LocalAnvil(key) as anvil:
        with Sandbox(tmp_path, claude_cli, anvil.url, key) as box:
            box.install()
            done, events = box.session()
            assert done.returncode == 0, done.stderr[-2000:]
            result = box.wait_result()

    assert events[-1]["result"] == FINAL_TEXT
    assert result["state"] == "seal_requested" and not result["acknowledged_incomplete"]
    [run_id] = anvil.runs
    assert result["run_id"] == run_id
    run = anvil.runs[run_id]
    assert run["status"] == "sealed_complete", run.get("seal_error")
    assert run["created"]["adapter"] == "claude-code"
    manifest = run["manifest"]
    assert manifest["execution_outcome"] == "succeeded"
    assert manifest["capture_gaps"] == [] and manifest["replay_eligibility"] == "ineligible"
    stored = anvil.events(run_id)
    assert manifest["event_count"] == len(stored) == result["events"]
    # Every recorded event disclaims replay safety; only the SDK's run lifecycle events do not.
    assert all(event["payload"]["replay_safe"] is False for event in stored
               if event["type"] not in ("run.started", "run.completed"))

    # Conversation order: prompt, then each scripted step's text and tool call.
    kinds = [event["type"] for event in stored]
    assert kinds[0] == "run.started" and kinds[-1] == "run.completed"
    started = stored[0]["payload"]
    assert started["adapter"] == "claude-code"
    assert started["input"]["claude_code_version"] == claude_version
    assert started["input"]["session_id"] == events[-1]["session_id"]
    assert "capture.gap" not in kinds
    [prompt] = [p for p in payloads(stored, "message.created") if p["role"] == "user"]
    assert prompt["content"] == "go"
    texts = [block["text"] for p in payloads(stored, "message.created") if p["role"] == "assistant"
             for block in p["content"]["content"] if block.get("type") == "text"]
    assert texts == ["step 1", "step 2", "step 3", FINAL_TEXT]

    # Built-in tool calls: each request is resolved by a completion on its invocation.
    requested = [e for e in stored if e["type"] == "tool.requested"]
    completed = [e for e in stored if e["type"] == "tool.completed"]
    assert [e["payload"]["tool_name"] for e in requested] == ["Write", "Edit", "Bash"]
    assert [e["payload"]["tool_name"] for e in completed] == ["Write", "Edit", "Bash"]
    assert [e["invocation_id"] for e in requested] == [e["invocation_id"] for e in completed]
    assert len({e["invocation_id"] for e in requested}) == 3
    assert requested[0]["payload"]["arguments"]["content"].startswith("hello\nDB_PASSWORD=[REDACTED]\n")
    assert completed[2]["payload"]["result"]["stdout"].count("[REDACTED]") == 11
    # Edit's result does not repeat the whole file; its before snapshot holds it, bounded.
    assert "originalFile" not in completed[1]["payload"]["result"]

    # Restore data: the file before and after each edit, on the edit's invocation.
    changes = [e for e in stored if e["type"] == "state.checkpoint"
               and e["payload"]["label"] == "claude_code.file_change"]
    assert [e["invocation_id"] for e in changes] == [e["invocation_id"] for e in requested[:2]]
    write, edit = (e["payload"]["state"] for e in changes)
    assert write["path"] == edit["path"] == "notes.txt"
    assert write["before"] == {"path": "notes.txt", "exists": False}
    assert write["after"]["content"] == edit["before"]["content"]
    assert write["after"]["content"].startswith("hello\nDB_PASSWORD=[REDACTED]\n")
    assert edit["after"]["content"] == write["after"]["content"].replace("hello", "hello world", 1)
    assert edit["after"]["sha256"] != edit["before"]["sha256"]
    # The file holds named credentials, so the snapshots that carry them no
    # longer restore it byte for byte: the empty file before the Write still does.
    assert [change["payload"]["redactions"] for change in changes] == [
        ["/state/after/content"], ["/state/after/content", "/state/before/content"]]
    assert write["complete"] is False and edit["complete"] is False
    [start] = checkpoint(stored, "claude_code.working_tree.start")
    assert [f["path"] for f in start["files"]] == ["README.md", "secrets.env"] and start["complete"]
    assert all(len(f["sha256"]) == 64 for f in start["files"])
    [end] = checkpoint(stored, "claude_code.working_tree.end")
    assert [f["path"] for f in end["files"]] == ["README.md", "build.txt", "notes.txt", "secrets.env"]
    # Bash wrote build.txt and appended to the edited notes.txt. No edit tool
    # explains either, so both end states are kept; notes.txt from its Edit's after.
    built, appended = end["unattributed_changes"]
    assert built["path"] == "build.txt" and built["before"] is None
    assert built["after"]["content"] == "generated\n"
    assert appended["path"] == "notes.txt"
    assert appended["before"] == {"sha256": edit["after"]["sha256"], "size": edit["after"]["size"]}
    assert appended["after"]["content"] == edit["after"]["content"] + "from bash\n"
    # notes.txt's end snapshot was redacted, so the end tree cannot be restored exactly.
    assert end["complete"] is False

    # No credential left the plugin: the raw request bodies, before the server's
    # policy ran, hold none of them, and the SDK said where it scrubbed.
    sent = b"".join(anvil.bodies)
    for name, value in box.secrets.items():
        assert value.encode() not in sent, f"{name} canary was sent to Anvil"
    assert any(p.startswith("/result/stdout") for p in completed[2]["payload"]["redactions"])

    # The buffer is gone, nothing was left behind as a gap, and nothing left the host.
    data = box.data()
    assert not list((data / "sessions").glob("*")) and not list((data / "uploading").glob("*"))
    assert not (data / "capture-gaps.jsonl").exists()
    assert {path for _, path in anvil.requests} <= {
        f"/v1/projects/{anvil.project_id}/runs",
        f"/v1/runs/{run_id}/events:batch?project_id={anvil.project_id}",
        f"/v1/runs/{run_id}:seal?project_id={anvil.project_id}&acknowledge_incomplete=false"}
    box.assert_local_only()


def test_a_resumed_session_is_recorded_from_its_own_session_start(claude_cli, tmp_path):
    key = "anvil-resume-key-" + "0346"
    with LocalAnvil(key) as anvil:
        with Sandbox(tmp_path, claude_cli, anvil.url, key) as box:
            box.install()
            done, events = box.session()
            assert done.returncode == 0, done.stderr[-2000:]
            box.wait_result()
            session = events[-1]["session_id"]
            resumed, again = box.session("--resume", session, prompt="again")
            assert resumed.returncode == 0, resumed.stderr[-2000:]
            result = box.wait_result(2)

    assert again[-1]["session_id"] == session and again[-1]["result"] == FINAL_TEXT
    first, second = anvil.runs
    assert result["run_id"] == second and not result["acknowledged_incomplete"]
    assert anvil.runs[first]["status"] == anvil.runs[second]["status"] == "sealed_complete"
    stored = anvil.events(second)
    assert stored[0]["payload"]["input"]["session_id"] == session
    assert stored[0]["payload"]["input"]["source"] == "resume"
    # Only what followed the resume: its prompt and answer, no earlier tool call and no gap.
    assert [event["type"] for event in stored] == [
        "run.started", "state.checkpoint", "message.created", "message.created",
        "state.checkpoint", "run.completed"]
    assert [p["content"] for p in payloads(stored, "message.created") if p["role"] == "user"] == ["again"]
    [answer] = [p for p in payloads(stored, "message.created") if p["role"] == "assistant"]
    assert answer["content"]["content"] == [{"type": "text", "text": FINAL_TEXT}]
    [start] = checkpoint(stored, "claude_code.working_tree.start")
    [end] = checkpoint(stored, "claude_code.working_tree.end")
    assert start["files"] == end["files"] and end["unattributed_changes"] == []
    box.assert_local_only()


def test_a_forked_session_is_recorded_from_its_own_session_start(claude_cli, tmp_path):
    key = "anvil-fork-key-" + "0346"
    with LocalAnvil(key) as anvil:
        with Sandbox(tmp_path, claude_cli, anvil.url, key) as box:
            box.install()
            done, events = box.session()
            assert done.returncode == 0, done.stderr[-2000:]
            box.wait_result()
            session = events[-1]["session_id"]
            # A fork gets a new session ID and a transcript holding a copy of the history.
            forked, fork = box.session("--resume", session, "--fork-session", prompt="fork")
            assert forked.returncode == 0, forked.stderr[-2000:]
            result = box.wait_result(2)

    fork_session = fork[-1]["session_id"]
    assert fork_session != session and fork[-1]["result"] == FINAL_TEXT
    first, second = anvil.runs
    assert result["run_id"] == second and not result["acknowledged_incomplete"]
    assert anvil.runs[first]["status"] == anvil.runs[second]["status"] == "sealed_complete"
    stored = anvil.events(second)
    started = stored[0]["payload"]["input"]
    assert (started["session_id"], started["source"], started["model"]) == (fork_session, "fork", MODEL)
    # Only what followed the fork: its prompt and answer, no copied tool call and no gap.
    assert [event["type"] for event in stored] == [
        "run.started", "state.checkpoint", "message.created", "message.created",
        "state.checkpoint", "run.completed"]
    assert [p["content"] for p in payloads(stored, "message.created") if p["role"] == "user"] == ["fork"]
    [answer] = [p for p in payloads(stored, "message.created") if p["role"] == "assistant"]
    assert answer["content"]["content"] == [{"type": "text", "text": FINAL_TEXT}]
    [start] = checkpoint(stored, "claude_code.working_tree.start")
    [end] = checkpoint(stored, "claude_code.working_tree.end")
    assert start["files"] == end["files"] and end["unattributed_changes"] == []
    box.assert_local_only()


def test_unreachable_anvil_leaves_claude_code_unchanged_and_records_a_capture_gap(claude_cli, tmp_path):
    key = "anvil-unreachable-key-0346"
    expected = baseline(claude_cli, tmp_path / "baseline", key)
    with Sandbox(tmp_path / "recorded", claude_cli, f"http://127.0.0.1:{_closed_port()}/v1", key) as box:
        box.install()
        done, events = box.session()
        result = box.wait_result()

    assert box.behavior(done, events) == expected
    assert result["state"] == "capture_gap" and result["run_id"] is None
    assert result["session_id"] == events[-1]["session_id"]
    gaps = [json.loads(line) for line in (box.data() / "capture-gaps.jsonl").read_text().splitlines()]
    assert [(gap["session_id"], gap["reason"]) for gap in gaps] == [
        (events[-1]["session_id"], "exporter_failure")]
    # The gap names what was lost, never what the session contained.
    data_files = "".join(path.read_text() for path in box.data().rglob("*") if path.is_file())
    for value in box.secrets.values():
        assert value not in data_files
    assert not list((box.data() / "sessions").glob("*"))
    box.assert_local_only()


def test_disabled_plugin_records_nothing_and_leaves_claude_code_unchanged(claude_cli, tmp_path):
    key = "anvil-disabled-key-0346"
    expected = baseline(claude_cli, tmp_path / "baseline", key)
    with LocalAnvil(key) as anvil:
        with Sandbox(tmp_path / "disabled", claude_cli, anvil.url, key) as box:
            box.install()
            disabled = box.claude("plugin", "disable", PLUGIN)
            assert disabled.returncode == 0, disabled.stdout + disabled.stderr
            done, events = box.session()
            # A recorder that ran would have handed off by now; give it time anyway.
            time.sleep(2)

    settings = json.loads((box.config / "settings.json").read_text())
    assert settings["enabledPlugins"][PLUGIN] is False
    assert "hooks" not in settings
    assert box.behavior(done, events) == expected
    assert anvil.requests == [] and anvil.runs == {}
    assert not (box.data() / "sessions").exists() and not (box.data() / "results").exists()
    box.assert_local_only()


def test_flags_are_recorded_in_order_and_never_reach_the_model(claude_cli, tmp_path):
    key = "anvil-marker-key-" + "0346"
    with LocalAnvil(key) as anvil:
        with Sandbox(tmp_path, claude_cli, anvil.url, key) as box:
            box.install()
            planted = box.secrets["DB_PASSWORD"]
            code, turns = box.conversation(
                "go", '/anvil-flag "broke the migration"', f"/anvil-flag leaked DB_PASSWORD={planted}",
                "again")
            result = box.wait_result()
            requests = list(box.model.requests)

    assert code == 0
    answers = [turn[-1]["result"] for turn in turns]
    assert answers[0] == answers[3] == FINAL_TEXT
    # Each flag is confirmed in place of a model turn.
    assert "Anvil flag recorded: broke the migration" in answers[1]
    assert "Anvil flag recorded: leaked DB_PASSWORD=" in answers[2]
    assert all(turn[-1]["subtype"] == "success" for turn in turns)
    assert not [event for turn in turns[1:3] for event in turn if event.get("type") == "assistant"]
    # Nothing about either flag reached the model: four requests for the
    # scripted tool steps, one for "again", and no flag text in any of them.
    assert len([r for r in requests if r.get("tools")]) == 5
    sent_to_model = json.dumps(requests)
    assert "anvil-flag" not in sent_to_model and "broke the migration" not in sent_to_model

    assert result["state"] == "seal_requested" and not result["acknowledged_incomplete"]
    [run_id] = anvil.runs
    assert anvil.runs[run_id]["status"] == "sealed_complete"
    stored = anvil.events(run_id)
    # Both flags sit after the first prompt's last reply and before "again", in order.
    order = [(event["type"], event["payload"].get("label") or event["payload"].get("role"))
             for event in stored]
    first_flag = order.index(("state.checkpoint", "claude_code.flag"))
    assert order[first_flag - 1] == ("message.created", "assistant")
    assert order[first_flag:first_flag + 3] == [
        ("state.checkpoint", "claude_code.flag"), ("state.checkpoint", "claude_code.flag"),
        ("message.created", "user")]
    assert stored[first_flag - 1]["payload"]["content"]["content"] == [{"type": "text", "text": FINAL_TEXT}]
    assert stored[first_flag + 2]["payload"]["content"] == "again"
    flags = [stored[first_flag]["payload"], stored[first_flag + 1]["payload"]]
    assert [flag["state"]["reason"] for flag in flags] == [
        "broke the migration", "leaked DB_PASSWORD=[REDACTED]"]
    assert flags[1]["redactions"] == ["/state/reason"]
    last_reply = stored[first_flag - 1]["payload"]["content"]["message_id"]
    assert {(flag["state"]["last_message_id"], flag["state"]["last_tool_use_id"]) for flag in flags} == {
        (last_reply, "toolu_scripted_3")}
    assert flags[0]["state"]["flagged_at"] <= flags[1]["state"]["flagged_at"]
    # The flag prompts are not recorded as conversation either.
    assert [p["content"] for p in payloads(stored, "message.created") if p["role"] == "user"] == ["go", "again"]
    assert planted.encode() not in b"".join(anvil.bodies)
    box.assert_local_only()


def test_flagging_without_a_configured_recorder_says_so_and_does_not_fail(claude_cli, tmp_path):
    key = "anvil-unconfigured-key-0346"
    with Sandbox(tmp_path, claude_cli, f"http://127.0.0.1:{_closed_port()}/v1", key) as box:
        box.install()
        env = box.env()
        del env["ANVIL_URL"]
        done = subprocess.run(
            [box.binary, "-p", "--output-format", "stream-json", "--verbose", "--model", MODEL,
             "--", "/anvil-flag broke the migration"],
            cwd=box.work, env=env, capture_output=True, text=True, timeout=RUN_TIMEOUT,
            stdin=subprocess.DEVNULL)
        requests = list(box.model.requests)

    events = [json.loads(line) for line in done.stdout.splitlines() if line.strip()]
    assert done.returncode == 0, done.stderr[-2000:]
    assert events[-1]["subtype"] == "success"
    assert "Anvil recorder is not configured, so nothing was recorded." in events[-1]["result"]
    assert requests == []
    assert not box.data().exists()
    box.assert_local_only()


def test_local_mode_seals_the_session_to_disk_and_sends_nothing(claude_cli, claude_version, tmp_path):
    key = "anvil-local-key-" + "0465"
    runs = tmp_path / "runs"
    with Sandbox(tmp_path, claude_cli, None, key, recorder_dir=runs) as box:
        box.install()
        done, events = box.session()
        assert done.returncode == 0, done.stderr[-2000:]
        result = box.wait_result()

    assert events[-1]["result"] == FINAL_TEXT
    assert result["state"] == "sealed" and not result["acknowledged_incomplete"]
    [path] = runs.iterdir()
    assert result["path"] == str(path) and path.name == f"{result['run_id']}.anvil"
    assert private(path) and private(runs)
    # The server's import verification accepts it: integrity, reseal, policy.
    recording, stored = read(path)
    manifest = recording["manifest"]
    assert manifest["capture_completeness"] == "sealed_complete"
    assert manifest["execution_outcome"] == "succeeded" and manifest["capture_gaps"] == []
    assert manifest["event_count"] == len(stored) == result["events"]
    started = stored[0]["payload"]
    assert started["adapter"] == "claude-code"
    assert started["input"]["claude_code_version"] == claude_version
    assert started["input"]["session_id"] == events[-1]["session_id"]
    kinds = [event["type"] for event in stored]
    assert kinds[-1] == "run.completed" and "capture.gap" not in kinds
    assert [p["tool_name"] for p in payloads(stored, "tool.completed")] == ["Write", "Edit", "Bash"]
    [end] = checkpoint(stored, "claude_code.working_tree.end")
    assert [f["path"] for f in end["files"]] == ["README.md", "build.txt", "notes.txt", "secrets.env"]
    text = json.dumps(recording)
    for name, value in box.secrets.items():
        if name != "anvil_key":  # No server, so no capture key is configured or printed.
            assert value not in text, f"{name} canary was sealed to disk"
    data = box.data()
    assert not (data / "capture-gaps.jsonl").exists()
    assert not list((data / "sessions").glob("*")) and not list((data / "uploading").glob("*"))
    box.assert_local_only()


def test_one_session_sealed_locally_and_by_anvil_is_the_same_run(claude_cli, tmp_path):
    key = "anvil-both-key-" + "0465"
    runs = tmp_path / "runs"
    with LocalAnvil(key) as anvil:
        with Sandbox(tmp_path, claude_cli, anvil.url, key, recorder_dir=runs) as box:
            box.install()
            done, events = box.session()
            assert done.returncode == 0, done.stderr[-2000:]
            result = box.wait_result()

    [run_id] = anvil.runs
    [path] = runs.iterdir()
    assert result["state"] == "seal_requested" and result["run_id"] == run_id
    assert result["local"]["state"] == "sealed" and result["local"]["path"] == str(path)
    assert anvil.runs[run_id]["status"] == "sealed_complete"
    # Equal events, payloads included, once identifiers and times are mapped,
    # and the server's seal over them is the server's manifest.
    recording = assert_same_run(path, anvil.events(run_id), anvil.runs[run_id]["manifest"])
    text = json.dumps(recording)
    for name, value in box.secrets.items():
        assert value not in text, f"{name} canary was sealed to disk"
    box.assert_local_only()
