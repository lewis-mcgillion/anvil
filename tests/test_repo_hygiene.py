"""Build output never enters the repository."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def tracked_files() -> list[str]:
    result = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"],
                            capture_output=True, text=True, check=True)
    return [path for path in result.stdout.split("\0") if path]


def test_no_compiled_python_is_tracked():
    compiled = [path for path in tracked_files()
                if "__pycache__/" in path or path.endswith((".pyc", ".pyo"))]
    assert compiled == []
