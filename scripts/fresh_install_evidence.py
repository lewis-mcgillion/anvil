"""Install the Compose deployment from nothing by following its README, and record it.

Runs, from deploy/compose and against a project name no other deployment uses:
`docker compose up -d --wait postgres`, then the README's shell block (migrations,
runtime role, API), then `docker compose up -d --build web`, then waits for the
API's readiness check and the dashboard. Every step's command, exit status and
duration go into the report with the host, Docker and image details. The
deployment and its volume are removed afterwards. Needs Docker with Compose v2:

    python scripts/fresh_install_evidence.py --environment NAME --output FILE
"""

import argparse
import json
import os
import platform
import re
import secrets
import subprocess
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "deploy/compose"
PROJECT = "anvil-fresh-install"


def readme_commands() -> str:
    blocks = re.findall(r"```sh\n(.*?)```", (COMPOSE / "README.md").read_text(), re.S)
    if len(blocks) != 1:
        raise RuntimeError("deploy/compose/README.md must hold exactly one sh block")
    return blocks[0]


def run(steps: list, name: str, command: list[str], environment: dict) -> None:
    started = time.monotonic()
    result = subprocess.run(command, cwd=COMPOSE, env=environment, capture_output=True, text=True)
    steps.append({"step": name, "command": command, "exit_code": result.returncode,
                  "seconds": round(time.monotonic() - started, 2),
                  "output_tail": (result.stdout + result.stderr)[-2000:]})
    if result.returncode != 0:
        raise RuntimeError(f"{name} failed with exit code {result.returncode}")


def wait_for(steps: list, name: str, url: str, timeout: float = 120) -> None:
    started = time.monotonic()
    last = None
    while time.monotonic() - started < timeout:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                steps.append({"step": name, "url": url, "status": response.status,
                              "seconds": round(time.monotonic() - started, 2),
                              "body": response.read(200).decode(errors="replace")})
                return
        except OSError as error:
            last = str(error)
        time.sleep(1)
    steps.append({"step": name, "url": url, "status": None, "error": last,
                  "seconds": round(time.monotonic() - started, 2)})
    raise RuntimeError(f"{name} not ready after {timeout} seconds")


def output(command: list[str], environment: dict) -> str:
    return subprocess.run(command, cwd=COMPOSE, env=environment, capture_output=True, text=True).stdout.strip()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--environment", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    environment = {**os.environ, "COMPOSE_PROJECT_NAME": PROJECT,
                   "ANVIL_POSTGRES_PASSWORD": secrets.token_urlsafe(24),
                   "ANVIL_POSTGRES_RUNTIME_PASSWORD": secrets.token_urlsafe(24),
                   "ANVIL_CURSOR_SECRET": secrets.token_urlsafe(24)}
    steps: list = []
    report = {"environment": args.environment,
              "measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "revision": subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True,
                                         text=True).stdout.strip(),
              "host": {"uname": " ".join(platform.uname()), "cpu_count": os.cpu_count(),
                       "docker": output(["docker", "version", "--format", "{{json .}}"], environment),
                       "compose": output(["docker", "compose", "version", "--short"], environment)},
              "steps": steps}
    started = time.monotonic()
    try:
        run(steps, "start postgres", ["docker", "compose", "up", "-d", "--wait", "postgres"], environment)
        run(steps, "README migrations, runtime role and API", ["bash", "-ec", readme_commands()], environment)
        run(steps, "start dashboard", ["docker", "compose", "up", "-d", "--build", "web"], environment)
        wait_for(steps, "API ready", "http://127.0.0.1:8080/health/ready")
        wait_for(steps, "dashboard served", "http://127.0.0.1:3000/")
        report["passed"] = True
    except RuntimeError as error:
        report["passed"], report["failure"] = False, str(error)
    finally:
        report["install_seconds"] = round(time.monotonic() - started, 2)
        report["containers"] = output(["docker", "compose", "ps", "--all", "--format", "json"], environment)
        report["images"] = output(["docker", "compose", "images", "--format", "json"], environment)
        report["log_tail"] = output(["docker", "compose", "logs", "--no-color", "--tail", "60"], environment)
        subprocess.run(["docker", "compose", "--profile", "worker", "down", "--volumes"], cwd=COMPOSE,
                       env=environment, capture_output=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    print(json.dumps({key: report.get(key) for key in ("environment", "passed", "failure", "install_seconds")}))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
