"""The container images and the README install line install what the code imports.

Each test works on a fresh copy of the tracked files, as a clone or a Docker
build context would see them. A Dockerfile is simulated: COPY copies into a
scratch filesystem root and RUN pip install installs into an empty target,
without third-party dependencies. The check then runs with ``python -S`` and a
scrubbed environment, so the development environment's editable installs are
invisible and only the target plus the third-party packages are importable.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
THIRD_PARTY = sysconfig.get_paths()["purelib"]


@pytest.fixture(scope="module")
def clone(tmp_path_factory: pytest.TempPathFactory) -> Path:
    destination = tmp_path_factory.mktemp("clone")
    tracked = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
    ).stdout.decode().split("\0")
    for name in filter(None, tracked):
        source = ROOT / name
        if source.is_file():
            (destination / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination / name)
    return destination


def _instructions(dockerfile: Path) -> list[tuple[str, str]]:
    result = []
    for line in dockerfile.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            keyword, _, rest = line.partition(" ")
            result.append((keyword.upper(), rest.strip()))
    return result


def _pip_install(arguments: list[str], cwd: Path, target: Path) -> None:
    subprocess.run(
        [sys.executable, "-m", "pip", "install", "-q", "--no-deps", "--target", str(target), *arguments],
        check=True,
        cwd=cwd,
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


def _build_image(dockerfile: Path, context: Path, scratch: Path) -> tuple[Path, Path, list[str]]:
    """Simulate the Dockerfile. Return the image's site directory, workdir and default command."""
    root = scratch / "image"
    site = scratch / "site"
    workdir = "/"
    command: list[str] = []
    installs = 0
    for keyword, rest in _instructions(dockerfile):
        inside = root / workdir.lstrip("/")
        if keyword == "WORKDIR":
            workdir = os.path.join(workdir, rest)
            (root / workdir.lstrip("/")).mkdir(parents=True, exist_ok=True)
        elif keyword == "COPY":
            source, destination = rest.split()
            copied = root / os.path.join(workdir, destination).lstrip("/")
            shutil.copytree(context / source, copied, dirs_exist_ok=True)
        elif keyword == "RUN" and "pip install" in rest:
            words = shlex.split(rest)
            arguments = [
                str(root / word.lstrip("/")) if word.startswith("/") else word
                for word in words[words.index("install") + 1 :]
                if word != "--no-cache-dir"
            ]
            _pip_install(arguments, inside, site)
            installs += 1
        elif keyword == "CMD":
            command = json.loads(rest)
    assert installs, f"{dockerfile.name} installs nothing"
    return site, root / workdir.lstrip("/"), command


def test_api_image_installs_everything_the_api_and_worker_import(clone: Path, tmp_path: Path) -> None:
    site, _, _ = _build_image(clone / "deploy/containers/api.Dockerfile", clone, tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()

    result = _isolated(site, outside, "-c", "import anvil_server.app, anvil_server.worker")

    assert result.returncode == 0, result.stderr


def test_sdk_image_default_command_prints_the_sdk_version(clone: Path, tmp_path: Path) -> None:
    # CI builds this image with sdk/python as the context.
    site, workdir, command = _build_image(
        clone / "deploy/containers/sdk.Dockerfile", clone / "sdk/python", tmp_path
    )
    assert command[0] == "python"
    version = re.search(r'__version__ = "([^"]+)"', (clone / "sdk/python/anvil/__init__.py").read_text())
    assert version is not None

    result = _isolated(site, workdir, *command[1:])

    assert result.returncode == 0, result.stderr
    assert result.stdout == version.group(1) + "\n"


def test_readme_install_command_collects_the_server_tests(clone: Path, tmp_path: Path) -> None:
    commands = re.findall(r"^pip install [^\n`]+$", (clone / "README.md").read_text(), re.MULTILINE)
    assert len(commands) == 1, f"README must print one install command, found {commands}"
    words = shlex.split(commands[0])
    site = tmp_path / "site"
    _pip_install(words[2:], clone, site)

    result = _isolated(site, clone, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--collect-only", "server/tests")

    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-4000:]
    assert "error" not in result.stdout.splitlines()[-1]
