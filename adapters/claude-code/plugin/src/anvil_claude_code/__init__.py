"""Anvil session recorder plugin for Claude Code (Apache-2.0).

Hook-time code uses only the standard library. The uploader needs the Anvil
capture SDK (``anvil-schema``) importable from the hook's interpreter.
"""

PLUGIN_NAME = "anvil-recorder"
PLUGIN_VERSION = "0.1.0"
ADAPTER = "claude-code"
# The only Claude Code version whose hook payloads and transcripts this plugin
# was verified against. Sessions from any other version are not uploaded; a
# local capture gap records why.
SUPPORTED_CLAUDE_CODE = "2.1.348"
