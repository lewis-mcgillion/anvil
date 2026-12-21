"""Every ``anvil <command>`` the docs name in code spans is registered in the CLI (issue #543).

The docs once listed seven commands that did not exist, and named
``anvil jobs cancel`` as a way to cancel a job.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import typer

from anvil_server.cli import app

ROOT = Path(__file__).resolve().parents[1]
DOCUMENTS = sorted([ROOT / "README.md", *(ROOT / "docs").rglob("*.md")])
SPAN = re.compile(r"`anvil ([^`]+)`")
WORD = re.compile(r"[a-z][a-z0-9-]*")


def _unregistered(span: str) -> str | None:
    """The first word of ``anvil <span>`` that names no command, or None if it resolves."""
    command = typer.main.get_command(app)
    for word in span.split():
        subcommands = getattr(command, "commands", None)
        if subcommands is None:
            return None
        if WORD.fullmatch(word) is None or word not in subcommands:
            return word
        command = subcommands[word]
    return None


def _documented() -> list[tuple[str, str]]:
    return [(str(path.relative_to(ROOT)), match.group(1))
            for path in DOCUMENTS for match in SPAN.finditer(path.read_text())]


def test_docs_name_cli_commands() -> None:
    assert {"test run", "export claude-eval", "corpus add"} <= {span for _, span in _documented()}


@pytest.mark.parametrize(("document", "span"), _documented())
def test_documented_cli_command_is_registered(document: str, span: str) -> None:
    word = _unregistered(span)
    assert word is None, f"{document} names `anvil {span}`, but `{word}` is not a registered command"


@pytest.mark.parametrize("span", ["jobs cancel", "test validate", "playback replay", "recording export/import"])
def test_unregistered_commands_are_caught(span: str) -> None:
    assert _unregistered(span) is not None


@pytest.mark.parametrize("span", ["playback", "test run", "export claude-eval <run_id>.anvil --out x"])
def test_registered_commands_resolve(span: str) -> None:
    assert _unregistered(span) is None
