"""Fail when Compose, CI and the README disagree on the PostgreSQL major version."""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCES = {
    "deploy/compose/compose.yaml": r"image:\s*postgres:(\d+)",
    ".github/workflows/ci.yml": r"image:\s*postgres:(\d+)",
    "README.md": r"PostgreSQL (\d+)",
}


def postgres_majors(root: Path = ROOT) -> dict[str, set[str]]:
    found = {}
    for relative, pattern in SOURCES.items():
        majors = set(re.findall(pattern, (root / relative).read_text()))
        if not majors:
            raise ValueError(f"{relative} names no PostgreSQL major version")
        found[relative] = majors
    return found


def check(root: Path = ROOT) -> str:
    found = postgres_majors(root)
    majors = set().union(*found.values())
    if len(majors) != 1:
        raise ValueError(f"PostgreSQL major versions drift: {found}")
    return majors.pop()


if __name__ == "__main__":
    try:
        print(f"PostgreSQL {check()} everywhere")
    except (OSError, ValueError) as error:
        print(f"PostgreSQL version check failed: {error}", file=sys.stderr)
        raise SystemExit(1) from error
