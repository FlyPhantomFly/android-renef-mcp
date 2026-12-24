"""Small shims so the tests run against both mcp 1.x and mcp 2.x.

mcp 2.x renamed several Python attributes (``inputSchema`` -> ``input_schema``,
``isError`` -> ``is_error``) and replaced the in-memory test helper with
``mcp.Client``. The wire protocol is unchanged.
"""

from __future__ import annotations

from contextlib import asynccontextmanager


@asynccontextmanager
async def memory_session(server_obj):
    """An initialized in-memory client session for a FastMCP/MCPServer object."""
    try:
        from mcp.shared.memory import create_connected_server_and_client_session
    except ImportError:  # mcp 2.x
        from mcp import Client

        async with Client(server_obj) as client:
            yield client
        return
    async with create_connected_server_and_client_session(server_obj._mcp_server) as session:
        yield session


def input_schema(tool) -> dict:
    """A tool's JSON input schema."""
    schema = getattr(tool, "input_schema", None)
    return schema if schema is not None else tool.inputSchema


def is_error(result) -> bool:
    """Whether a tool call result is an error."""
    for name in ("is_error", "isError"):
        value = getattr(result, name, None)
        if value is not None:
            return bool(value)
    return False
