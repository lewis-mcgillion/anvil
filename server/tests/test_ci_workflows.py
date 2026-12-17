"""The required `verify` check covers every workflow, and actions are pinned by commit."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).parents[2] / ".github/workflows"
PINNED = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d+(\.\d+)*$")


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def triggers(workflow: dict) -> dict:
    # YAML 1.1 reads the bare key `on` as the boolean True.
    on = workflow[True]
    return on if isinstance(on, dict) else {name: None for name in ([on] if isinstance(on, str) else on)}


def ci_jobs() -> dict:
    return load(WORKFLOWS / "ci.yml")["jobs"]


def test_every_other_pull_request_workflow_runs_inside_verify():
    jobs = ci_jobs()
    called = {job["uses"].removeprefix("./.github/workflows/"): name
              for name, job in jobs.items() if "uses" in job}
    verify_needs = set(jobs["verify"]["needs"])
    for path in sorted(WORKFLOWS.glob("*.yml")):
        if path.name == "ci.yml":
            continue
        on = triggers(load(path))
        if "workflow_call" not in on:
            continue
        assert "pull_request" not in on and "push" not in on, path.name
        assert path.name in called, f"{path.name} is reusable but ci.yml never calls it"
        assert called[path.name] in verify_needs, f"verify does not wait for {path.name}"
    for required in ("runner-isolation.yml", "dashboard-e2e.yml", "adk-e2e.yml",
                     "contracts.yml", "schema-contract.yml"):
        assert required in called and called[required] in verify_needs, required


def test_verify_fails_when_a_needed_job_fails_and_skips_only_on_cancel():
    verify = ci_jobs()["verify"]
    assert verify["if"] == "${{ !cancelled() }}"
    script = verify["steps"][0]["run"]
    assert 'v["result"]!="success"' in script and "sys.exit(1 if bad else 0)" in script


def test_runner_isolation_fails_rather_than_skips_the_docker_isolation_tests():
    text = (WORKFLOWS / "runner-isolation.yml").read_text()
    assert "server/tests/test_runner_docker_isolation.py" in text
    assert "grep -q '^SKIPPED' /tmp/runner-tests.log" in text


def test_every_action_is_pinned_to_a_commit_with_its_tag_in_a_comment():
    for path in sorted(WORKFLOWS.glob("*.yml")):
        for line in path.read_text().splitlines():
            match = re.match(r"^\s*(?:- )?uses: (.+)$", line)
            if not match or match.group(1).startswith("./"):
                continue
            assert PINNED.match(match.group(1)), f"{path.name}: {line.strip()}"


BRANCH_PUSH = "(github.event_name == 'push' && github.ref != 'refs/heads/main') && github.ref"
CANCEL = "${{ github.event_name == 'pull_request' || (github.event_name == 'push' && github.ref != 'refs/heads/main') }}"


def test_a_newer_branch_or_pull_request_push_cancels_the_older_run_but_main_is_never_cancelled():
    for path in sorted(WORKFLOWS.glob("*.yml")):
        workflow = load(path)
        on = triggers(workflow)
        if "workflow_call" in on:
            # Inside a call github.workflow names the caller, so a group here
            # would collide with the caller's and deadlock.
            assert "concurrency" not in workflow, path.name
            continue
        if "pull_request" not in on:
            continue
        concurrency = workflow.get("concurrency")
        assert concurrency, f"{path.name} has no concurrency group"
        group = concurrency["group"]
        assert "github.event.pull_request.number" in group, path.name
        assert "github.run_id" in group, path.name
        # A push to a branch other than main shares one group per branch, so a
        # newer push cancels the older push run as well as the older PR run.
        assert BRANCH_PUSH in group, path.name
        assert concurrency["cancel-in-progress"] == CANCEL, path.name
