"""Record the example's Claude Code session with anvil-recorder, as a stand-in for a live session.

The session is the one ``model.py`` plays for the plugin as it is now: the
prompt "Check stock for SKU A, then update notes.txt and write summary.txt.",
then the tool calls :func:`model.plan` picks from the ``stock-notes`` skill's
description. No Claude Code runs. Instead the recorder's own hooks and
uploader see those calls, as they would in a live session, and upload them to
an in-memory capture endpoint that scrubs and seals events with the Anvil
server's own code (``adapters/claude-code/tests/claude_eval_session.py``).

``python session.py --out FILE`` writes the sealed recording archive, the file
``GET /v1/projects/{project_id}/recordings/{recording_id}/archive`` returns,
and prints the recorded tool calls. ``ANVIL`` names the Anvil checkout.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE / "plugin" / "skills" / "stock-notes" / "SKILL.md"
sys.path.insert(0, str(Path(os.environ["ANVIL"]) / "adapters" / "claude-code" / "tests"))

import model  # noqa: E402
from claude_eval_session import record  # noqa: E402
from anvil_server.bundles import verify_importable_recording  # noqa: E402


def description() -> str:
    found = re.search(r"^description: *(.*)$", SKILL.read_text(), re.M)
    return found.group(1) if found else ""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True)
    out = parser.parse_args().out
    skill = description()
    with tempfile.TemporaryDirectory() as scratch:
        archive = record(Path(scratch), plan=lambda work: model.plan(str(work), skill))
    recording, events, _ = verify_importable_recording(archive)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(archive)
    print(json.dumps({"recording": recording["manifest"]["capture_completeness"],
                      "tool_calls": [event.payload["tool_name"] for event in events
                                     if event.type == "tool.requested"]}))


if __name__ == "__main__":
    main()
