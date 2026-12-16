"""The Makefile targets the README names work from a fresh clone and stay in the tree.

Running them for real needs npm and a package index, so these read the
commands `make --dry-run` would execute.
"""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def commands(target: str) -> list[str]:
    result = subprocess.run(["make", "--dry-run", "--no-print-directory", "-C", str(ROOT), target],
                            capture_output=True, text=True, check=True)
    return result.stdout.splitlines()


def wheel_command(target: str) -> list[str]:
    [line] = [line for line in commands(target) if "pip wheel" in line]
    return shlex.split(line)


def installs_before_building(target: str) -> bool:
    script = "\n".join(commands(target))
    return 0 <= script.find("npm ci") < script.find("npm run build")


def test_lint_installs_the_dashboard_before_building_it():
    assert installs_before_building("lint")


def test_build_installs_the_dashboard_before_building_it():
    assert installs_before_building("build")


def test_build_names_the_server_project_as_a_path():
    words = wheel_command("build")
    assert "./server" in words and "server" not in words


def test_build_writes_the_wheel_and_its_scratch_space_inside_the_repository():
    words = wheel_command("build")
    out = words[words.index("-w") + 1]
    assert (ROOT / out).resolve() == ROOT / "dist"
    for line in commands("build"):
        if "python" in line or "npm" in line:
            [tmpdir] = [word.split("=", 1)[1] for word in shlex.split(line) if word.startswith("TMPDIR=")]
            assert Path(tmpdir).resolve().is_relative_to(ROOT)
    paths = [word.split("=", 1)[-1] for line in commands("build") for word in shlex.split(line)]
    assert all(Path(path).resolve().is_relative_to(ROOT) for path in paths if path.startswith("/"))


def test_build_outputs_are_ignored():
    ignored = subprocess.run(
        ["git", "-C", str(ROOT), "check-ignore", "--no-index", "dist/anvil_server-0.1.0-py3-none-any.whl",
         "server/build/lib/anvil_server/app.py", "build/tmp/pip-wheel-x"],
        capture_output=True, text=True)
    assert ignored.stdout.splitlines() == ["dist/anvil_server-0.1.0-py3-none-any.whl",
                                           "server/build/lib/anvil_server/app.py",
                                           "build/tmp/pip-wheel-x"]
