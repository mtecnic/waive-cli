#!/usr/bin/env python3
"""An MCP server over stdio: two arithmetic tools, one JSON-RPC message per line.

Standard library only and no `import waive` -- this is a file you own. waive spawns it
with the command and arguments you registered:

    waive mcp add calc python3 calc_server.py

The three methods a server must answer are `initialize`, `tools/list` and
`tools/call`; anything else gets a JSON-RPC "method not found". A message with no
`id` is a notification and is never answered.
"""

import json
import sys

TOOLS = [
    {
        "name": "add",
        "description": "Add two numbers",
        "inputSchema": {
            "type": "object",
            "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
            "required": ["a", "b"],
        },
    },
    {
        "name": "multiply",
        "description": "Multiply two numbers",
        "inputSchema": {
            "type": "object",
            "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
            "required": ["a", "b"],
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


def text(value):
    return {"content": [{"type": "text", "text": str(value)}]}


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
            continue  # a notification wants no answer
        if method == "initialize":
            reply(rid, {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "serverInfo": {"name": "calc", "version": "1"},
            })
        elif method == "tools/list":
            reply(rid, {"tools": TOOLS})
        elif method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            first = arguments.get("a", 0)
            second = arguments.get("b", 0)
            if name == "add":
                reply(rid, text(first + second))
            elif name == "multiply":
                reply(rid, text(first * second))
            else:
                reply(rid, error={"code": -32601, "message": f"no tool {name}"})
        else:
            reply(rid, error={"code": -32601, "message": f"unknown method {method}"})


if __name__ == "__main__":
    main()
