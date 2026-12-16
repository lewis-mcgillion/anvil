"""Validate and apply PostgreSQL migrations in the documented order."""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
COMPOSE_README = "deploy/compose/README.md"
MIGRATIONS = (
    "0001_core",
    "0002_authorization",
    "0002_jobs",
    "0002_administration",
    "0003_run_metadata",
    "0004_seal_jobs",
    "0005_agent_versions",
    "0006_archive_jobs",
    "0007_comparisons",
    "0008_privacy_deletion",
    "0008_attempt_evidence",
    "0009_fault_reports",
    "0010_background_jobs",
    "0011_capture_quota",
    "0012_scrub_key_secrets",
    "0013_reexecutions",
    "0014_suites",
    "0015_artifact_run_scope",
    "0016_project_rls",
    "0017_open_capture_index",
    "0018_retention_index",
)


def validate_migrations(root: Path = ROOT, migrations: tuple[str, ...] = MIGRATIONS) -> None:
    files = {path.stem for path in (root / "migrations").glob("*.sql")}
    expected = set(migrations)
    if files != expected:
        missing = sorted(files - expected)
        absent = sorted(expected - files)
        raise ValueError(f"migration order mismatch: unlisted={missing}, missing={absent}")

    documentation = (root / "docs" / "compatibility.md").read_text(encoding="utf-8")
    documented_section = documentation.rsplit("Apply migrations in order:", 1)[-1].split("\n\n", 1)[0]
    documented = tuple(re.findall(r"`(\d{4}_[^`]+)`", documented_section))
    if documented != migrations:
        raise ValueError(
            f"documented migration order mismatch: expected={migrations}, documented={documented}"
        )

    compose = (root / COMPOSE_README).read_text(encoding="utf-8")
    loop = re.search(r"for migration in (.*?); do", compose, re.DOTALL)
    listed = tuple(re.findall(r"\d{4}_\w+", loop.group(1))) if loop else ()
    if listed != migrations:
        raise ValueError(
            f"{COMPOSE_README} migration order mismatch: expected={migrations}, documented={listed}"
        )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="validate the migration order only")
    args = parser.parse_args()
    try:
        validate_migrations()
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    if not args.check:
        for migration in MIGRATIONS:
            subprocess.run(
                ["psql", "-v", "ON_ERROR_STOP=1", "-f", f"migrations/{migration}.sql"],
                cwd=ROOT,
                check=True,
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
