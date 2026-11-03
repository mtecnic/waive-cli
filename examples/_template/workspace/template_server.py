#!/usr/bin/env python3
"""A minimal MCP server over stdio: one JSON-RPC message per line, one tool.

Standard library only, and no `import waive` -- this is a user's file. Register it
with `waive mcp add template python3 template_server.py`.
"""

import json
import sys

TOOLS = [
    {
        "name": "echo",
        "description": "Echo a message back",
        "inputSchema": {
            "type": "object",
            "properties": {"message": {"type": "string"}},
            "required": ["message"],
        },
    },
]


def reply(rid, result=None, error=None):
    message = {"jsonrpc": "2.0", "id": rid}
    if error is not None:
        message["error"] = error
    else:
        message["result"] = result
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        request = json.loads(line)
        method = request.get("method")
        rid = request.get("id")
        params = request.get("params") or {}
        if rid is None:
            continue  # a notification needs no answer
        if method == "initialize":
            reply(rid, {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "serverInfo": {"name": "template", "version": "1"},
            })
        elif method == "tools/list":
            reply(rid, {"tools": TOOLS})
        elif method == "tools/call" and params.get("name") == "echo":
            text = (params.get("arguments") or {}).get("message", "")
            reply(rid, {"content": [{"type": "text", "text": text}]})
        else:
            reply(rid, error={"code": -32601, "message": f"unknown method {method}"})


if __name__ == "__main__":
    main()
