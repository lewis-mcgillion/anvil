"""Claude Code command hook: append the hook payload to a JSONL log.

Usage: hook_recorder.py LOG [RESPONSE_JSON]. RESPONSE_JSON, when given, is
printed as the hook's output (for example a PreToolUse decision).
"""

import json
import sys

payload = json.load(sys.stdin)
with open(sys.argv[1], "a") as log:
    log.write(json.dumps(payload) + "\n")
if len(sys.argv) > 2:
    print(sys.argv[2])
