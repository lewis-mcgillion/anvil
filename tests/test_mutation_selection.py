"""scripts/mutation.sh mutation-tests only the package source files a branch changed."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "mutation.sh"
ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "MUTATION_BASE": "main",
}
TRACKED = [
    "server/anvil_server/routes.py",
    "server/anvil_server/gone.py",
    "server/anvil_server/runner_pb2.py",
    "sdk/python/anvil/_client.py",
    "docs/sdk.md",
]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "scripts").mkdir()
    shutil.copy(SCRIPT, tmp_path / "scripts" / "mutation.sh")
    for name in TRACKED:
        write(tmp_path / name)
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "base")
    git(tmp_path, "checkout", "-qb", "change")
    return tmp_path


def test_lists_only_changed_package_sources(repo: Path) -> None:
    changed = [
        "server/anvil_server/routes.py",
        "server/anvil_server/suites/parser.py",
        "sdk/python/anvil/_client.py",
        "sdk/python/anvil_schema/_validator.py",
    ]
    ignored = [
        "server/anvil_server/runner_pb2.py",
        "server/anvil_server/test_helpers.py",
        "server/tests/test_routes.py",
        "sdk/python/tests/test_client.py",
        "sdk/python/_build.py",
        "scripts/apply_migrations.py",
        "tests/test_guarantees.py",
        "docs/sdk.md",
    ]
    for name in changed + ignored:
        write(repo / name, "changed = True\n")
    (repo / "server/anvil_server/gone.py").unlink()
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "change")

    listed = run(repo, "--list").stdout.split()

    assert sorted(listed) == sorted(changed)


def test_docs_only_change_passes_without_running_mutmut(repo: Path) -> None:
    write(repo / "docs/sdk.md", "new words\n")
    git(repo, "commit", "-qam", "docs")

    assert "nothing to test" in run(repo).stdout


def write(path: Path, text: str = "x = 1\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, env=ENV, check=True)


def run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # PYTHON points nowhere, so reaching the mutmut install step fails the test.
    env = {**ENV, "PYTHON": "/nonexistent/python"}
    result = subprocess.run(["bash", "scripts/mutation.sh", *args], cwd=repo, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result
