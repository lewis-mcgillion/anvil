"""The CLI gates a suite on the server, with every case run in the real isolated runner.

Needs PostgreSQL (ANVIL_TEST_DATABASE_URL), Docker, root, the runner seccomp
profile (ANVIL_RUNNER_SECCOMP_PROFILE), the digest-pinned runner image
(ANVIL_RUNNER_IMAGE) and the same image with a changed prompt
(ANVIL_RUNNER_REGRESSED_IMAGE). The `Runner isolation` workflow builds both.
"""

import os
import shutil

import pytest

from test_postgres_capture import _project
from test_postgres_integration import engine, new_uuid7  # noqa: F401
from test_postgres_reexecutions import captured_recording
from test_postgres_suites import gate, job_statuses, manifest_hash, serving
from test_suite_runs import suite_yaml

IMAGE = os.environ.get("ANVIL_RUNNER_IMAGE", "")
REGRESSED = os.environ.get("ANVIL_RUNNER_REGRESSED_IMAGE", "")
MISSING = [reason for missing, reason in (
    (not shutil.which("docker"), "Docker is not installed"),
    (not IMAGE, "ANVIL_RUNNER_IMAGE is not set"),
    (not REGRESSED, "ANVIL_RUNNER_REGRESSED_IMAGE is not set"),
    (not os.environ.get("ANVIL_RUNNER_SECCOMP_PROFILE"), "ANVIL_RUNNER_SECCOMP_PROFILE is not set"),
    (os.geteuid() != 0, "the runner supervisor must run as root"),
) if missing]
pytestmark = pytest.mark.skipif(bool(MISSING), reason="; ".join(MISSING))


@pytest.mark.asyncio
async def test_baseline_passes_and_a_regressed_image_fails_the_gate(engine, tmp_path):
    project, headers = await _project(engine, ("suites:write", "suites:read"))
    token = headers["Authorization"].removeprefix("Bearer ")
    recording_id, production_calls = await captured_recording(engine, project)
    manifest = await manifest_hash(engine, project, recording_id)
    baseline, regressed = tmp_path / "baseline.yaml", tmp_path / "regressed.yaml"
    baseline.write_text(suite_yaml(manifest, IMAGE))
    regressed.write_text(suite_yaml(manifest, REGRESSED))

    async with serving(engine) as api:
        code, report, log = await gate(engine, project, api, token, baseline, "--format", "junit")
        print(log)
        assert code == 0, log
        assert 'tests="1"' in report and 'failures="0"' in report and 'errors="0"' in report

        code, report, log = await gate(engine, project, api, token, regressed, "--format", "junit")
        print(log)
        assert code == 1, log
        assert 'failures="1"' in report and 'errors="0"' in report
        assert "attempt failed: fixture_mismatch; outcome: fail (mismatch)" in log

    assert production_calls == ["provider", "tool", "provider"]
    assert sorted(await job_statuses(engine, project)) == [
        ("reexecution", "failed"), ("reexecution", "succeeded"),
        ("suite_run", "succeeded"), ("suite_run", "succeeded")]
