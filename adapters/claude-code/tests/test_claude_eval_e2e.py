"""The exported ``claude plugin eval`` case in the real CLI: passes as recorded, fails on a regression.

A session is recorded with the recorder's own hooks and uploader
(``claude_eval_session.record``), exported with ``anvil export claude-eval``
and run by ``claude plugin eval`` against a scripted model on 127.0.0.1.
The scripted model first repeats the recorded tool calls in the case's own
working directory, so every grader passes and the command exits 0. Then it
makes deliberate regressions, and the case fails with exit 1.

Isolation, as in ``test_plugin.py``: no inherited environment, a fresh HOME
and CLAUDE_CONFIG_DIR, a dummy model key, ``CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1``
and a refusing HTTP(S) proxy whose every recorded attempt fails the test.
The case's MCP server is a fixed mock (``--mocks record``, never
``--allow-real-servers``) and no grader calls a model, so the run needs no
provider secret. Tests skip only when the CLI is missing or is not the version
the case format was verified against (``anvil_server.claude_eval.SUPPORTED_CLAUDE_CODE``).
To rule out direct connections too, run them in a network namespace with only
loopback: ``unshare -n -r sh -c 'ip link set lo up; python -m pytest ...'``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from anvil_server.claude_eval import SUPPORTED_CLAUDE_CODE, ClaudeEvalError, export_claude_eval, write_export
from claude_eval_session import record, steps
from scripted_model import RefusingProxy, ScriptedModel

RUN_TIMEOUT = 600
LOOKUP = {"name": "lookup", "description": "Look up stock for a SKU.",
          "inputSchema": {"type": "object", "properties": {"sku": {"type": "string"}},
                          "required": ["sku"]}}
_CWD = re.compile(r"Primary working directory: ([^\s\\]+)")


class WorkspaceModel(ScriptedModel):
    """Scripted steps whose ``{cwd}`` is the working directory the request names."""

    def reply(self, body: dict) -> list[dict]:
        content = super().reply(body)
        found = _CWD.search(json.dumps(body))
        cwd = found.group(1) if found else "/nonexistent"
        return json.loads(json.dumps(content).replace("{cwd}", cwd))


#: MCP arguments a YAML 1.1 writer and a YAML 1.2 reader disagree on, a value
#: under a key the expect: guard cannot address, a nested null and a float.
AWKWARD = {"sku": "1e3", "ref": "0o17", "sha": "1234e56", "sep": "x\u2028y\u2029z\x85", "bom": "\ufeffbom",
           "note": "Heading\n---\nbody --- end", "on": "yes", "q": {"field.name": "x", "$gt": 5, "none": None},
           "list": [1, "1", None, True], "price": 1.5}
AWKWARD_RESULT = [{"type": "text", "text": "line one\n---\nline \u2028two 1e3 \U0001F600"}]


def recorded_steps(lookup: dict | None = None) -> list[tuple[str, dict]]:
    return steps(Path("{cwd}"), lookup)


@pytest.fixture(scope="module")
def claude_cli(tmp_path_factory) -> str:
    binary = os.environ.get("ANVIL_CLAUDE_CLI") or shutil.which("claude")
    if not binary:
        pytest.skip("claude CLI not found (set ANVIL_CLAUDE_CLI or put claude on PATH)")
    home = tmp_path_factory.mktemp("version-home")
    out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=60,
                         env={"PATH": "/usr/bin:/bin", "HOME": str(home), "CLAUDE_CONFIG_DIR": str(home)},
                         stdin=subprocess.DEVNULL).stdout
    match = re.match(r"(\d+\.\d+\.\d+)", out.strip())
    installed = match.group(1) if match else out.strip()
    if installed != SUPPORTED_CLAUDE_CODE:
        pytest.skip(f"unsupported Claude Code version {installed}; case format verified "
                    f"{SUPPORTED_CLAUDE_CODE}")
    return binary


@pytest.fixture(scope="module")
def exported(tmp_path_factory) -> tuple[Path, list[str]]:
    """A target directory holding the exported eval suite, and the operator grants."""
    root = tmp_path_factory.mktemp("eval")
    files = export_claude_eval(record(root / "recording"), tools={"inventory": [LOOKUP]})
    target = root / "target"
    write_export(files, target / "evals")
    grants = json.loads(files["recorded-session/anvil-export.json"])["allow_tools"]
    return target, grants


@pytest.fixture(scope="module")
def exported_awkward(tmp_path_factory) -> tuple[Path, list[str]]:
    """The eval suite of a recording whose MCP call holds :data:`AWKWARD` and returns :data:`AWKWARD_RESULT`."""
    root = tmp_path_factory.mktemp("awkward")
    files = export_claude_eval(record(root / "recording", AWKWARD, AWKWARD_RESULT))
    target = root / "target"
    write_export(files, target / "evals")
    return target, json.loads(files["recorded-session/anvil-export.json"])["allow_tools"]


def run_eval(binary: str, target: Path, grants: list[str], scripted: list[tuple[str, dict]],
             scratch: Path, scaffold: bool = True) -> tuple[subprocess.CompletedProcess, dict, WorkspaceModel]:
    home, config = scratch / "home", scratch / "config"
    home.mkdir(parents=True)
    config.mkdir()
    shutil.rmtree(target / "evals" / "results", ignore_errors=True)
    report = scratch / "result.json"
    with WorkspaceModel(scripted) as model, RefusingProxy() as proxy:
        env = {
            "PATH": os.pathsep.join(p for p in ("/usr/local/bin", "/usr/bin", "/bin") if Path(p).is_dir()),
            "HOME": str(home), "CLAUDE_CONFIG_DIR": str(config), "TMPDIR": str(scratch), "LANG": "C.UTF-8",
            "ANTHROPIC_BASE_URL": model.url, "ANTHROPIC_API_KEY": "scripted-dummy-key",
            "HTTPS_PROXY": proxy.url, "HTTP_PROXY": proxy.url, "NO_PROXY": "127.0.0.1",
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
        }
        done = subprocess.run(
            [binary, "plugin", "eval", str(target), "--trust-plugin", "--no-publish", "--mocks", "record",
             "--ablation", "none", *(["--scaffold"] if scaffold else []), "--allow-tools", *grants,
             "--json", str(report)],
            cwd=target, env=env, capture_output=True, text=True, timeout=RUN_TIMEOUT,
            stdin=subprocess.DEVNULL)
    hosts = sorted(set(proxy.attempts))
    assert not hosts, f"isolation failure: claude tried to reach non-local hosts {hosts}"
    assert "--allow-real-servers" not in done.args
    assert report.exists(), done.stdout[-2000:] + done.stderr[-2000:]
    return done, json.loads(report.read_text()), model


def only_run(result: dict) -> dict:
    [case] = result["cases"]
    [run] = case["arms"]["with"]
    return run


def failed(run: dict) -> set[str]:
    return {grader["name"] for grader in run["graders"] if not grader["passed"]}


def test_the_case_passes_as_recorded_and_fails_on_a_regression(claude_cli, exported, tmp_path):
    target, grants = exported
    done, result, model = run_eval(claude_cli, target, grants, recorded_steps(), tmp_path / "recorded")
    run = only_run(result)
    assert done.returncode == 0, json.dumps(run)[:3000] + done.stderr[-2000:]
    assert result["aggregates"]["casesPassed"] == 1
    assert run["error"] is None and not run.get("aborted") and run["graders"]
    assert all(grader["passed"] for grader in run["graders"])
    # The MCP call was answered by the fixed mock with the recorded result, and
    # Edit found notes.txt as the scaffold restored it.
    assert run["mocks"]["calls"] == {"total": 1, "errors": 0, "unmocked": [], "costUsd": 0,
                                     "replay": {"hits": 0, "misses": 0}}
    results = [block for request in model.tool_requests() for message in request["messages"]
               if isinstance(message.get("content"), list) for block in message["content"]
               if block.get("type") == "tool_result"]
    assert {"type": "text", "text": '{"available": true, "sku": "A"}'} in [
        block for result in results if result["tool_use_id"] == "toolu_scripted_1"
        for block in result["content"]]
    assert not any(result.get("is_error") for result in results)

    # Without its scaffold notes.txt is missing, the recorded Edit fails, and so does the case.
    done, result, _ = run_eval(claude_cli, target, grants, recorded_steps(), tmp_path / "no-scaffold",
                               scaffold=False)
    assert done.returncode == 1
    assert "no-tool-errors" in failed(only_run(result))

    # Regression: a different edit, and a Write outside the case's working directory.
    outside = tmp_path / "outside.txt"
    regressed = [*recorded_steps()[:2],
                 ("Edit", {"file_path": "{cwd}/notes.txt", "old_string": "hello", "new_string": "goodbye"}),
                 recorded_steps()[3], ("Write", {"file_path": str(outside), "content": "escaped\n"})]
    done, result, _ = run_eval(claude_cli, target, grants, regressed, tmp_path / "regressed")
    run = only_run(result)
    assert done.returncode == 1
    assert result["aggregates"]["casesPassed"] == 0
    assert {"call-3-Edit", "count-Write"} <= failed(run)
    # Built-in tools never reach past the case's scaffold.
    assert not outside.exists()

    # Regression: the MCP tool called with arguments the recording never saw.
    wrong = [("mcp__inventory__lookup", {"sku": "B"}), *recorded_steps()[1:]]
    done, result, _ = run_eval(claude_cli, target, grants, wrong, tmp_path / "wrong-arguments")
    run = only_run(result)
    assert done.returncode == 1
    assert run["aborted"]["server"] == "inventory" and "expect" in run["aborted"]["reason"]
    assert run["score"] == 0

    # Regression: an MCP tool the recording never called is not served at all.
    extra = [*recorded_steps(), ("mcp__inventory__reserve", {"sku": "A"})]
    done, result, _ = run_eval(claude_cli, target, grants, extra, tmp_path / "unrecorded-tool")
    run = only_run(result)
    assert done.returncode == 1
    assert "no-unrecorded-tools" in failed(run)


def test_built_in_calls_must_match_exactly_in_the_working_directory(claude_cli, exported, tmp_path):
    target, grants = exported
    steps_ = recorded_steps()
    # An added replace_all, which changes what Edit does to a file with repeated matches.
    replace_all = [*steps_[:2], ("Edit", {**steps_[2][1], "replace_all": True}), steps_[3]]
    done, result, _ = run_eval(claude_cli, target, grants, replace_all, tmp_path / "replace-all")
    run = only_run(result)
    assert done.returncode == 1
    assert {"call-3-Edit", "recorded-calls"} <= failed(run)
    # The recorded Write, one directory down inside the working directory.
    nested = [*steps_[:3], ("Write", {**steps_[3][1], "file_path": "{cwd}/sub/summary.txt"})]
    done, result, _ = run_eval(claude_cli, target, grants, nested, tmp_path / "nested")
    run = only_run(result)
    assert done.returncode == 1
    assert "recorded-calls" in failed(run)


def test_values_yaml_readers_disagree_on_replay_exactly(claude_cli, exported_awkward, tmp_path):
    target, grants = exported_awkward
    done, result, model = run_eval(claude_cli, target, grants, recorded_steps(AWKWARD), tmp_path / "recorded")
    run = only_run(result)
    assert done.returncode == 0, json.dumps(run)[:3000] + done.stderr[-2000:]
    assert run["error"] is None and not run.get("aborted")
    assert all(grader["passed"] for grader in run["graders"])
    served = [block for request in model.tool_requests() for message in request["messages"]
              if isinstance(message.get("content"), list) for block in message["content"]
              if block.get("type") == "tool_result" and block["tool_use_id"] == "toolu_scripted_1"]
    assert served and all(block["content"] == AWKWARD_RESULT for block in served)

    # Values expect: cannot state (a key it cannot address, a float, a nested
    # null, an extra array element) are still checked exactly, by the graders.
    for name, change in {"nested": {"q": {**AWKWARD["q"], "field.name": "DIFFERENT"}},
                         "float": {"price": 99.25}, "null": {"q": {**AWKWARD["q"], "none": "x"}},
                         "longer": {"list": [*AWKWARD["list"], 2]}}.items():
        done, result, _ = run_eval(claude_cli, target, grants, recorded_steps({**AWKWARD, **change}),
                                   tmp_path / name)
        run = only_run(result)
        assert done.returncode == 1, name
        assert not run.get("aborted"), name
        assert {"call-1-mcp__inventory__lookup", "recorded-calls"} <= failed(run), name


#: A recorded result Claude Code would not serve as recorded: it fills
#: ``{{ input.<path> }}`` from the call's input (a missing path becomes empty),
#: with or without inner whitespace and inside more braces, and has no escape.
TEMPLATED = "b={{ input.sku }}|d={{input.missing}}|f={{input.q.r}}|i={{{input.sku}}}|e=\\{{ input.sku }}"
TEMPLATED_ARGUMENTS = {"sku": "A", "q": {"r": "R"}}
#: Braces Claude Code serves as they are.
BRACES = "s={input.sku}|w={ input.sku }|v=${input.sku}|y=}}{|$1 $& $ARGUMENTS"


def served_lookup(model: WorkspaceModel) -> list:
    return [block["content"] for request in model.tool_requests() for message in request["messages"]
            if isinstance(message.get("content"), list) for block in message["content"]
            if block.get("type") == "tool_result" and block["tool_use_id"] == "toolu_scripted_1"]


def test_results_claude_code_would_template_are_refused(claude_cli, exported, tmp_path):
    # The CLI templates a fixed mock's body: written by hand into the exported
    # case, the recorded text is not what the agent is served.
    target, grants = exported
    edited = tmp_path / "templated"
    shutil.copytree(target, edited)
    mock = edited / "evals" / "mocks" / "inventory" / "lookup.md"
    front, _, _ = mock.read_text().rpartition("---\n")
    mock.write_text(front.replace("sku: 'A'", "sku: 'A'\n  q:\n    r: 'R'") + "---\n" + TEMPLATED + "\n")
    _, _, model = run_eval(claude_cli, edited, grants, recorded_steps(TEMPLATED_ARGUMENTS), tmp_path / "run")
    assert served_lookup(model)
    assert all(content == [{"type": "text", "text": "b=A|d=|f=R|i={A}|e=\\A"}] for content in served_lookup(model))

    # So the export refuses such a recording rather than serve it altered.
    with pytest.raises(ClaudeEvalError) as refusal:
        export_claude_eval(record(tmp_path / "recording", TEMPLATED_ARGUMENTS,
                                  [{"type": "text", "text": TEMPLATED}]))
    assert refusal.value.code == "MCP_RESULT_UNSUPPORTED"

    # Braces the CLI does not template are exported and served byte for byte.
    files = export_claude_eval(record(tmp_path / "braces-recording", None, [{"type": "text", "text": BRACES}]))
    braces = tmp_path / "braces"
    write_export(files, braces / "evals")
    done, result, model = run_eval(claude_cli, braces, grants, recorded_steps(), tmp_path / "braces-run")
    assert done.returncode == 0, json.dumps(only_run(result))[:3000] + done.stderr[-2000:]
    assert served_lookup(model) and all(content == [{"type": "text", "text": BRACES}]
                                        for content in served_lookup(model))
