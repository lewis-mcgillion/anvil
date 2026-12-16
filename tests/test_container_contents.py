"""The container images and the README install line install what the code imports.

Each test installs exactly the project directories a Dockerfile or the README
names, without their third-party dependencies, into an empty target. The check
then runs with ``python -S`` so the development environment's editable installs
are invisible, and only the target plus the third-party packages are importable.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import sysconfig
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONTAINERS = ROOT / "deploy" / "containers"
THIRD_PARTY = sysconfig.get_paths()["purelib"]

def _instructions(dockerfile: Path) -> list[tuple[str, str]]:
    result = []
    for line in dockerfile.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            keyword, _, rest = line.partition(" ")
            result.append((keyword.upper(), rest.strip()))
    return result

def _pip_targets(command: str) -> list[str]:
    words = shlex.split(command)
    start = words.index("install") + 1
    return [word for word in words[start:] if not word.startswith("-")]

def _install(projects: list[Path], target: Path) -> None:
    assert projects, "nothing to install"
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "-q", "--no-deps", "--target", str(target),
         *map(str, projects)],
        check=True,
        cwd=target.parent,
    )

def _isolated(target: Path, cwd: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    environment["PYTHONPATH"] = os.pathsep.join([str(target), THIRD_PARTY])
    return subprocess.run(
        [sys.executable, "-S", *arguments],
        capture_output=True,
        text=True,
        cwd=cwd,
        env=environment,
        timeout=300,
    )

def _image_projects(dockerfile: Path, context: Path) -> list[Path]:
    """The source directories a Dockerfile copies and then installs with pip."""
    copied: dict[str, Path] = {}
    workdir = "/"
    projects = []
    for keyword, rest in _instructions(dockerfile):
        if keyword == "WORKDIR":
            workdir = rest
        elif keyword == "COPY":
            source, destination = rest.split()
            copied[os.path.normpath(os.path.join(workdir, destination))] = context / source
        elif keyword == "RUN" and "pip install" in rest:
            for name in _pip_targets(rest):
                path = os.path.normpath(os.path.join(workdir, name))
                assert path in copied, f"{dockerfile.name} installs {name}, which it never copies"
                projects.append(copied[path])
    return projects

def _default_command(dockerfile: Path) -> list[str]:
    commands = [rest for keyword, rest in _instructions(dockerfile) if keyword == "CMD"]
    return json.loads(commands[-1])

def _readme_install_projects() -> list[Path]:
    readme = (ROOT / "README.md").read_text()
    commands = re.findall(r"^\s*(?:python -m )?pip install [^\n`]+$", readme, re.MULTILINE)
    assert len(commands) == 1, f"README must print one install command, found {commands}"
    return [ROOT / re.sub(r"\[[^\]]*\]$", "", target) for target in _pip_targets(commands[0])]

def test_api_image_installs_everything_the_api_and_worker_import(tmp_path: Path) -> None:
    target = tmp_path / "site"
    _install(_image_projects(CONTAINERS / "api.Dockerfile", ROOT), target)
    outside = tmp_path / "elsewhere"
    outside.mkdir()

    result = _isolated(target, outside, "-c", "import anvil_server.app, anvil_server.worker")

    assert result.returncode == 0, result.stderr

def test_sdk_image_default_command_prints_the_sdk_version(tmp_path: Path) -> None:
    target = tmp_path / "site"
    _install(_image_projects(CONTAINERS / "sdk.Dockerfile", ROOT / "sdk" / "python"), target)
    command = _default_command(CONTAINERS / "sdk.Dockerfile")
    assert command[0] == "python"
    version = re.search(r'__version__ = "([^"]+)"', (ROOT / "sdk/python/anvil/__init__.py").read_text())
    assert version is not None
    workdir = tmp_path / "app"
    workdir.mkdir()

    result = _isolated(target, workdir, *command[1:])

    assert result.returncode == 0, result.stderr
    assert result.stdout == version.group(1) + "\n"

def test_readme_install_command_collects_the_server_tests(tmp_path: Path) -> None:
    target = tmp_path / "site"
    _install(_readme_install_projects(), target)

    result = _isolated(target, ROOT, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                       "--collect-only", "server/tests")

    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]
    assert "error" not in result.stdout.splitlines()[-1]
