from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Optional

from mcp import ClientSession
from mcp.client.sse import sse_client

from src.core.interfaces import ToolContext, ToolSource, ToolSourceUnavailable, ToolSpec


SESSION_PARAMETER = "chat_id"
"""A tool parameter with this name is filled in here. The model neither sees nor chooses it."""


class McpToolError(Exception):
    """An MCP tool ran and reported a failure."""


class McpToolSource(ToolSource):
    """Tools served by an MCP server over SSE.

    Each operation opens its own connection. The server is local, so this is cheap, and a
    restarted server is picked up on the next turn without any reconnect logic.
    """

    label = "mcp"

    def __init__(self, sse_url: str):
        self._sse_url = sse_url
        self._tools_with_session: set[str] = set()

    async def list_specs(self, context: Optional[ToolContext]) -> list[ToolSpec]:
        try:
            async with self._connect() as session:
                listing = await session.list_tools()
        except Exception as error:
            raise ToolSourceUnavailable(_root_cause(error)) from error
        self._tools_with_session = {
            tool.name for tool in listing.tools if SESSION_PARAMETER in tool.inputSchema.get("properties", {})
        }
        return [
            ToolSpec(
                tool.name,
                _compact_text(tool.description or ""),
                _without_session_parameter(_without_titles(tool.inputSchema)),
                "mcp",
            )
            for tool in listing.tools
        ]

    async def call(self, name: str, arguments: dict, context: ToolContext) -> Any:
        if name in self._tools_with_session:
            arguments = {**arguments, SESSION_PARAMETER: context.session_id}
        try:
            async with self._connect() as session:
                result = await session.call_tool(name, arguments)
        except Exception as error:
            raise ToolSourceUnavailable(_root_cause(error)) from error
        text = "\n".join(part.text for part in result.content if getattr(part, "text", None))
        if result.isError:
            raise McpToolError(text)
        return text

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[ClientSession]:
        async with sse_client(self._sse_url, timeout=5) as (read_stream, write_stream):
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                yield session


def _root_cause(error: BaseException) -> str:
    """The MCP client wraps connection errors in nested exception groups."""
    while isinstance(error, BaseExceptionGroup):
        error = error.exceptions[0]
    return f"{type(error).__name__}: {error}"


def _compact_text(text: str) -> str:
    return "\n".join(line.strip() for line in text.strip().splitlines() if line.strip())


def _without_session_parameter(schema: dict) -> dict:
    visible = dict(schema)
    if "properties" in visible:
        visible["properties"] = {key: value for key, value in visible["properties"].items() if key != SESSION_PARAMETER}
    if "required" in visible:
        visible["required"] = [key for key in visible["required"] if key != SESSION_PARAMETER]
    return visible


def _without_titles(schema: Any) -> Any:
    """Drop generated ``title`` strings: they repeat the property names and cost context."""
    if isinstance(schema, dict):
        return {
            key: _without_titles(value)
            for key, value in schema.items()
            if not (key == "title" and isinstance(value, str))
        }
    if isinstance(schema, list):
        return [_without_titles(item) for item in schema]
    return schema
