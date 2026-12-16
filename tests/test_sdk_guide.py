"""The SDK guide's examples run as written and its structure is intact."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GUIDE = ROOT / "docs" / "sdk.md"


def section(title: str) -> str:
    text = GUIDE.read_text()
    start = text.index(f"\n## {title}\n")
    end = text.find("\n## ", start + 1)
    return text[start:] if end == -1 else text[start:end]


def python_blocks(text: str) -> list[str]:
    return re.findall(r"```python\n(.*?)```", text, re.S)


def test_the_spool_example_constructs_a_client(tmp_path: Path) -> None:
    [example] = python_blocks(section("Optional crash-recovery spool"))
    program = (
        "from anvil._types import uuid7\n"
        "project = uuid7()\n"
        + example
        + "\nassert client.spool is not None\nclient.close()\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, timeout=60,
        env={"HOME": str(tmp_path), "PYTHONPATH": str(ROOT / "sdk" / "python")},
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / ".anvil" / "spool").is_dir()


def test_every_section_heading_appears_once() -> None:
    headings = re.findall(r"^## (.+)$", GUIDE.read_text(), re.M)
    assert "OpenTelemetry correlation" in headings
    assert len(headings) == len(set(headings)), headings


def test_the_guide_has_no_stale_or_truncated_text() -> None:
    text = GUIDE.read_text()
    assert "There is no disk queue" not in text
    assert "an identities raise" not in text
    assert not re.search(r"\S`anvil\.otel\.map_span", text)
    assert text.endswith("\n") and not text.rstrip("\n").endswith(("`;", ";"))
