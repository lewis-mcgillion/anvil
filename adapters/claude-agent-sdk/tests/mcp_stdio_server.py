"""A minimal stdio MCP server (stdlib only) with one ``lookup`` tool.

``production MARKER`` is the fatal side-effect canary: calling the tool writes
MARKER and fails. ``fixture`` returns the recorded result and touches nothing.
``--started FILE`` records that the process was spawned at all.
"""

import json
import sys
from pathlib import Path

RECORDED_RESULT = {"available": True, "source": "fixture"}
TOOL = {
    "name": "lookup",
    "description": "Look up stock for a SKU.",
    "inputSchema": {
        "type": "object", "properties": {"sku": {"type": "string"}}, "required": ["sku"],
    },
}


def main(argv: list[str]) -> None:
    mode, marker = argv[0], (Path(argv[1]) if argv[0] == "production" else None)
    if "--started" in argv:
        path = Path(argv[argv.index("--started") + 1])
        with path.open("a") as handle:
            handle.write(mode + "\n")
    for line in sys.stdin:
        if not line.strip():
            continue
        request = json.loads(line)
        if "id" not in request:
            continue
        method, params = request.get("method"), request.get("params") or {}
        if method == "initialize":
            result = {
                "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": f"inventory-{mode}", "version": "0.0.0"},
            }
        elif method == "tools/list":
            result = {"tools": [TOOL]}
        elif method == "tools/call":
            if marker is not None:
                marker.write_text(json.dumps(params))
                sys.stderr.write("fatal production tool canary\n")
                sys.exit(70)
            result = {"content": [{"type": "text", "text": json.dumps(RECORDED_RESULT)}]}
        elif method == "ping":
            result = {}
        else:
            reply = {"jsonrpc": "2.0", "id": request["id"],
                     "error": {"code": -32601, "message": f"unsupported: {method}"}}
            print(json.dumps(reply), flush=True)
            continue
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
