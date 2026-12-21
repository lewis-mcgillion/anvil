"""Every ``anvil <command>`` the docs name is registered in the CLI (issue #543).

The docs once listed seven commands that did not exist, and named
``anvil jobs cancel`` as a way to cancel a job. Commands are read from
inline code spans and from the lines of fenced shell blocks.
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
FENCE = re.compile(r"^( *)(```+|~~~+)[ \t]*([\w-]*)[^\n]*\n(.*?)^\1\2[ \t]*$", re.MULTILINE | re.DOTALL)
SHELLS = {"", "sh", "bash", "shell", "console", "zsh"}
COMMAND_LINE = re.compile(r"^\s*(?:\$\s+)?(?:[A-Z_][A-Z0-9_]*=\S*\s+)*anvil\s+(.+?)\s*\\?\s*$")
WORD = re.compile(r"[a-z][a-z0-9-]*")


def _unregistered(span: str) -> str | None:
    """The first word of ``anvil <span>`` that names no command, or None if it resolves."""
    command = typer.main.get_command(app)
    for word in span.split():
        if word.startswith("-"):
            return None
        subcommands = getattr(command, "commands", None)
        if subcommands is None:
            return None
        if WORD.fullmatch(word) is None or word not in subcommands:
            return word
        command = subcommands[word]
    return None


def _commands(markdown: str) -> list[str]:
    """What follows ``anvil`` in each command the markdown names, spans first."""
    blocks = list(FENCE.finditer(markdown))
    prose = FENCE.sub("", markdown)
    spans = [match.group(1) for match in SPAN.finditer(prose)]
    lines = [line for block in blocks if block.group(3).lower() in SHELLS
             for line in block.group(4).splitlines()]
    return spans + [match.group(1) for line in lines if (match := COMMAND_LINE.match(line))]


def _documented() -> list[tuple[str, str]]:
    return [(str(path.relative_to(ROOT)), span)
            for path in DOCUMENTS for span in _commands(path.read_text())]


def test_docs_name_cli_commands() -> None:
    documented = {span for _, span in _documented()}
    assert {"test run", "export claude-eval", "corpus add"} <= documented
    assert "playback verify --recording run.json --expect <sha256>" in documented


@pytest.mark.parametrize(("document", "span"), _documented())
def test_documented_cli_command_is_registered(document: str, span: str) -> None:
    word = _unregistered(span)
    assert word is None, f"{document} names `anvil {span}`, but `{word}` is not a registered command"


@pytest.mark.parametrize(("markdown", "commands"), [
    ("Run `anvil test run`.", ["test run"]),
    ("```sh\nanvil jobs cancel <id>\n```\n", ["jobs cancel <id>"]),
    ("```\n$ anvil playback replay --recording run.json\n```\n", ["playback replay --recording run.json"]),
    ("```bash\nANVIL_TOKEN=x anvil test run suite.yaml \\\n  --api https://a\n```\n", ["test run suite.yaml"]),
    ("```python\nfrom anvil import AnvilClient\n```\n", []),
    ("```sh\npip install anvil\n```\n", []),
])
def test_commands_are_read_from_spans_and_shell_blocks(markdown: str, commands: list[str]) -> None:
    assert _commands(markdown) == commands


def test_unregistered_command_in_shell_block_is_caught() -> None:
    [command] = _commands("```sh\nanvil jobs cancel <id>\n```\n")
    assert _unregistered(command) == "jobs"


@pytest.mark.parametrize("span", ["jobs cancel", "test validate", "playback replay", "recording export/import"])
def test_unregistered_commands_are_caught(span: str) -> None:
    assert _unregistered(span) is not None


@pytest.mark.parametrize("span", ["playback", "test run", "export claude-eval <run_id>.anvil --out x",
                                  "playback --help", "--version"])
def test_registered_commands_resolve(span: str) -> None:
    assert _unregistered(span) is None
