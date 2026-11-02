"""MCP wire protocol types (ARCH.md §13).

JSON-RPC 2.0 over stdio or HTTP. Implemented directly rather than via the ``mcp``
package: the surface ramp needs is small -- initialize, tools, resources, prompts, and
the server's own requests for roots and sampling -- and a direct implementation avoids
a dependency that would pull in a large tree.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

PROTOCOL_VERSION = "2024-11-05"
JSONRPC_VERSION = "2.0"


@dataclass(slots=True)
class Request:
    method: str
    params: dict[str, Any] = field(default_factory=dict)
    id: int = 0

    def payload(self) -> dict[str, Any]:
        return {
            "jsonrpc": JSONRPC_VERSION,
            "id": self.id,
            "method": self.method,
            "params": self.params,
        }

    def encode(self) -> bytes:
        return (json.dumps(self.payload()) + "\n").encode()


@dataclass(slots=True)
class Notification:
    method: str
    params: dict[str, Any] = field(default_factory=dict)

    def payload(self) -> dict[str, Any]:
        return {"jsonrpc": JSONRPC_VERSION, "method": self.method, "params": self.params}

    def encode(self) -> bytes:
        return (json.dumps(self.payload()) + "\n").encode()


@dataclass(slots=True)
class Response:
    id: int | None
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    @property
    def error_message(self) -> str:
        if self.error is None:
            return ""
        return str(self.error.get("message") or self.error)

    @classmethod
    def decode(cls, line: str) -> Response | None:
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            return None
        return cls.from_payload(payload)

    @classmethod
    def from_payload(cls, payload: Any) -> Response | None:
        if not isinstance(payload, dict):
            return None
        return cls(
            id=payload.get("id"),
            result=payload.get("result") if isinstance(payload.get("result"), dict) else None,
            error=payload.get("error") if isinstance(payload.get("error"), dict) else None,
        )


@dataclass(slots=True)
class MCPToolSpec:
    """A tool as advertised by an MCP server."""

    name: str
    description: str = ""
    input_schema: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> MCPToolSpec | None:
        name = payload.get("name")
        if not isinstance(name, str) or not name:
            return None
        schema = payload.get("inputSchema") or payload.get("input_schema") or {}
        return cls(
            name=name,
            description=str(payload.get("description") or ""),
            input_schema=schema if isinstance(schema, dict) else {},
        )


def initialize_params(
    client_name: str = "ramp",
    version: str = "0.1.0",
    protocol_version: str | None = None,
    capabilities: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "protocolVersion": protocol_version or PROTOCOL_VERSION,
        "capabilities": capabilities or {},
        "clientInfo": {"name": client_name, "version": version},
    }


Kind = str  # "request" · "notification" · "response" · "invalid"


def classify(message: Any) -> Kind:
    """What an inbound JSON-RPC message is. A server sends requests of its own
    (`roots/list`, `sampling/createMessage`, `ping`) and notifications
    (`notifications/tools/list_changed`); treating everything as a response threw
    them away -- or, when a server's request id matched one of ours, resolved our
    pending call with the server's question."""
    if not isinstance(message, dict):
        return "invalid"
    if isinstance(message.get("method"), str):
        return "request" if "id" in message and message["id"] is not None else "notification"
    if "id" in message:
        return "response"
    return "invalid"


METHOD_NOT_FOUND = -32601
INTERNAL_ERROR = -32603


def flatten_contents(contents: Any) -> str:
    """`resources/read` contents -- text parts as text, binary ones described."""
    if not isinstance(contents, list):
        return "[empty resource]"
    parts: list[str] = []
    for item in contents:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("text"), str):
            parts.append(item["text"])
        elif "blob" in item:
            parts.append(f"[binary {item.get('mimeType') or 'data'}: {item.get('uri', '')}]")
    return "\n".join(parts) if parts else "[empty resource]"


def flatten_prompt(result: dict[str, Any]) -> str:
    """`prompts/get` messages as a transcript the model can read."""
    lines: list[str] = []
    if isinstance(result.get("description"), str):
        lines.append(result["description"])
    for message in result.get("messages") or []:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        text = content.get("text") if isinstance(content, dict) else None
        if isinstance(text, str):
            lines.append(f"[{message.get('role', 'user')}] {text}")
    return "\n\n".join(lines) if lines else "[empty prompt]"


def extract_text(result: dict[str, Any]) -> str:
    """Flatten an MCP tool result into text for the model.

    Content is a list of typed parts; non-text parts are described rather than
    dropped silently, so the model knows something came back it cannot read.
    """
    content = result.get("content")
    if not isinstance(content, list):
        return json.dumps(result)[:4000]

    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text" and isinstance(item.get("text"), str):
            parts.append(item["text"])
        elif kind == "image":
            parts.append("[image returned; ramp cannot display it]")
        elif kind == "resource":
            resource = item.get("resource")
            uri = resource.get("uri") if isinstance(resource, dict) else None
            parts.append(f"[resource: {uri or 'unknown'}]")

    return "\n".join(parts) if parts else "[empty result]"
