"""MCP client for external tool servers (ARCH.md §13)."""

from ramp.mcp.client import MCPClient, MCPServerConfig
from ramp.mcp.protocol import MCPToolSpec, extract_text
from ramp.mcp.registry import MCPManager, MCPTool, load_server_configs, save_server_configs

__all__ = [
    "MCPClient",
    "MCPManager",
    "MCPServerConfig",
    "MCPTool",
    "MCPToolSpec",
    "extract_text",
    "load_server_configs",
    "save_server_configs",
]
