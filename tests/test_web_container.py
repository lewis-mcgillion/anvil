"""The compose web service starts under its hardened settings.

The structural checks always run. With a Docker daemon, the runtime stage of
web.Dockerfile is built (with a stub dist in place of the npm build stage)
and run with exactly the web service's hardening options from compose.yaml.
"""

from __future__ import annotations

import shutil
import subprocess
import time
import urllib.request
import uuid
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "deploy" / "containers" / "web.Dockerfile"
COMPOSE = ROOT / "deploy" / "compose" / "compose.yaml"


def _web_service() -> dict:
    return yaml.safe_load(COMPOSE.read_text())["services"]["web"]


def _runtime_stage() -> list[str]:
    lines = DOCKERFILE.read_text().splitlines()
    start = max(index for index, line in enumerate(lines) if line.startswith("FROM "))
    return lines[start:]


def test_the_web_service_stays_hardened():
    web = _web_service()
    assert web["read_only"] is True
    assert web["cap_drop"] == ["ALL"]
    assert "cap_add" not in web
    assert "no-new-privileges:true" in web["security_opt"]


def test_nginx_runs_unprivileged_so_it_needs_no_capability():
    runtime = _runtime_stage()
    users = [line.split()[1] for line in runtime if line.startswith("USER ")]
    assert users and users[-1] not in {"root", "0"}


def _docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True, timeout=30).returncode == 0


def _get(url: str) -> int:
    with urllib.request.urlopen(url, timeout=5) as response:
        return response.status


@pytest.mark.skipif(not _docker_available(), reason="no Docker daemon")
def test_the_runtime_image_starts_with_the_compose_hardening(tmp_path):
    (tmp_path / "dist").mkdir()
    (tmp_path / "dist" / "index.html").write_text("<!doctype html><title>Anvil</title>")
    shutil.copytree(ROOT / "deploy", tmp_path / "deploy")
    (tmp_path / "Dockerfile").write_text(
        "FROM busybox AS build\nCOPY dist /app/web/dist\n" + "\n".join(_runtime_stage()) + "\n")
    tag = f"anvil-web-test:{uuid.uuid4().hex[:12]}"
    name = f"anvil-web-test-{uuid.uuid4().hex[:12]}"
    subprocess.run(["docker", "build", "-q", "-t", tag, str(tmp_path)], check=True, capture_output=True,
                   timeout=600)
    web = _web_service()
    options = ["--read-only"] if web["read_only"] else []
    options += [f"--tmpfs={path}" for path in web["tmpfs"]]
    options += [f"--security-opt={option}" for option in web["security_opt"]]
    options += [f"--cap-drop={capability}" for capability in web["cap_drop"]]
    try:
        subprocess.run(["docker", "run", "-d", "--name", name, "--add-host", "api:127.0.0.1",
                        "-p", "127.0.0.1::8080", *options, tag], check=True, capture_output=True, timeout=60)
        published = subprocess.run(["docker", "port", name, "8080/tcp"], capture_output=True, text=True,
                                   timeout=30)
        logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True, timeout=30)
        assert published.returncode == 0, "container exited: " + logs.stdout + logs.stderr
        port = published.stdout.split(":")[-1].strip()
        deadline = time.monotonic() + 20
        status = None
        while time.monotonic() < deadline and status != 200:
            try:
                status = _get(f"http://127.0.0.1:{port}/")
            except OSError:
                time.sleep(0.2)
        logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True, timeout=30)
        assert status == 200, logs.stdout + logs.stderr
        time.sleep(10)
        state = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}} {{.RestartCount}}", name],
                               check=True, capture_output=True, text=True, timeout=30).stdout.split()
        assert state == ["true", "0"]
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)
        subprocess.run(["docker", "rmi", "-f", tag], capture_output=True, timeout=60)
