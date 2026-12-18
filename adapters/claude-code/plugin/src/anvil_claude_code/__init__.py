"""Anvil session recorder plugin for Claude Code (Apache-2.0).

Hook-time code uses only the standard library. The uploader needs the Anvil
capture SDK (``anvil-schema``) importable from the hook's interpreter.
"""

import re

PLUGIN_NAME = "anvil-recorder"
PLUGIN_VERSION = "0.1.0"
ADAPTER = "claude-code"
# Claude Code versions whose hook payloads and transcripts this plugin was
# verified against: the recorder's end-to-end tests (tests/test_plugin.py) pass
# against each, run with a scripted local model, an isolated config and no
# network. Oldest first. To add a version, see docs/claude-code-plugin.md.
VERIFIED_CLAUDE_CODE = ("2.1.348", "2.1.349", "2.1.350", "2.1.351")
# The oldest verified version. Sessions from older versions are not uploaded;
# a local capture gap records why.
MINIMUM_CLAUDE_CODE = VERIFIED_CLAUDE_CODE[0]
# The single version this plugin once supported. Kept for callers that need
# one version that records cleanly; it is the minimum.
SUPPORTED_CLAUDE_CODE = MINIMUM_CLAUDE_CODE

# Each part is ASCII digits without a leading zero, at most nine of them: a
# longer part is no Claude Code version, and could exceed Python's limit on
# converting digit strings to int.
_PART = r"(0|[1-9][0-9]{0,8})"
_VERSION = re.compile(rf"{_PART}\.{_PART}\.{_PART}")


def version_support(version: object) -> str:
    """How the recorder treats a session from this Claude Code version.

    ``verified``: on ``VERIFIED_CLAUDE_CODE``, recorded as is. ``unverified``: a
    plain ``major.minor.patch`` newer than the minimum but not on the list,
    recorded with a ``capture.gap`` saying its formats are unverified.
    ``unsupported``: older than the minimum, or not a plain version string
    (a pre-release or build suffix, a part over nine digits, anything not a
    ``str``), so not uploaded. Never raises.
    """
    if not isinstance(version, str):
        return "unsupported"
    if version in VERIFIED_CLAUDE_CODE:
        return "verified"
    match = _VERSION.fullmatch(version)
    if match is None:
        return "unsupported"
    minimum = tuple(int(part) for part in MINIMUM_CLAUDE_CODE.split("."))
    return "unverified" if tuple(int(part) for part in match.groups()) > minimum else "unsupported"
