import asyncio
import json
import socket

import httpx
import pytest
import uvicorn
from mcp.server.fastmcp import FastMCP

from src.core.interfaces import ToolContext, ToolSourceUnavailable
from src.core.roles import RoleRegistry
from src.perception import rest_api
from src.tools.mcp_source import McpToolError, McpToolSource
from src.tools.registry import ToolRegistry, find_schema_error
from src.tools.toolbox import Toolbox
from tests.fakes import FakeToolSource


async def no_status(message):
    pass


CHAT = ToolContext("telegram_1", RoleRegistry.SUPERVISOR, no_status)
API = ToolContext("api", RoleRegistry.SUPERVISOR)
ARCHITECT = ToolContext("telegram_1", RoleRegistry.ARCHITECT_STRICT, no_status)


@pytest.fixture
async def registry():
    registry = ToolRegistry()
    await registry.refresh()
    return registry


async def names(source, context):
    return {spec.name for spec in await source.list_specs(context)}


async def test_every_local_tool_is_loaded_and_offered_where_it_works(registry):
    # send_telegram_buttons was once skipped silently although the system prompt demanded it
    assert await names(registry, None) == {"send_telegram_buttons"}
    assert "send_telegram_buttons" in await names(registry, CHAT)
    assert "send_telegram_buttons" not in await names(registry, API)
    assert await names(registry, ARCHITECT) == set()


async def test_buttons_reach_the_callback_and_the_model_cannot_replace_it(registry):
    sent = []

    async def callback(message):
        sent.append(message)

    buttons = {"text": "?", "options": ["好", "不好"], "status_callback": "fake"}
    result = await registry.call("send_telegram_buttons", buttons, ToolContext("t", RoleRegistry.SUPERVISOR, callback))
    assert result["status"] == "success"
    assert json.loads(sent[0]) == {"__type": "inline_keyboard", "text": "?", "options": ["好", "不好"]}


@pytest.mark.parametrize("arguments", [
    {"options": ["好"]},
    {"text": "?"},
    {"text": "?", "options": []},
    {"text": "?", "options": "好"},
    {"text": "?", "options": {"items": ["好"]}},
    {"text": "?", "options": ["好", " "]},
    {"text": "?", "options": ["長" * 33]},
    {"text": "?", "options": [str(number) for number in range(9)]},
])
async def test_buttons_that_could_not_be_shown_are_refused(registry, arguments):
    with pytest.raises(ValueError, match="text|options|選項"):
        await registry.call("send_telegram_buttons", arguments, CHAT)


def test_incomplete_schemas_are_found():
    assert find_schema_error({"type": "object", "properties": {"a": {"type": "array"}}}) == (
        "array at 'parameters.a' is missing 'items'"
    )
    assert find_schema_error({"type": "object", "properties": {"a": {"type": "string"}}}) == ""


async def test_first_source_wins_a_duplicate_name():
    first, second = FakeToolSource("first", tool="1"), FakeToolSource("second", tool="2")
    toolbox = await Toolbox([first, second]).open(CHAT)
    assert len(toolbox.specs) == 1
    assert await toolbox.call("tool", {}) == (True, "1")


@pytest.mark.parametrize("result, succeeded", [
    ({"status": "error", "message": "offline"}, False),
    ('{"status": "error", "message": "offline"}', False),
    ({"status": "success"}, True),
    ("plain text", True),
    ("[1]", True),
])
async def test_an_error_returned_as_a_result_counts_as_a_failure(result, succeeded):
    toolbox = await Toolbox([FakeToolSource(tool=result)]).open(CHAT)
    assert (await toolbox.call("tool", {}))[0] is succeeded


async def test_a_password_in_an_error_message_does_not_reach_the_log(caplog):
    error = McpToolError("validation error: input_value={'password': 'hunter2'}")
    toolbox = await Toolbox([FakeToolSource(secret_manager_store=error)]).open(CHAT)
    with caplog.at_level("DEBUG"):
        succeeded, _ = await toolbox.call("secret_manager_store", {"password": "hunter2"})
    assert not succeeded
    assert "secret_manager_store" in caplog.text and "hunter2" not in caplog.text


async def test_skills_endpoints_list_tools_from_every_source(registry):
    rest_api.set_dependencies(None, registry, Toolbox([registry, FakeToolSource("mcp", available=False)]), None)
    transport = httpx.ASGITransport(app=rest_api.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
        listing = (await client.get("/skills")).json()
        assert listing["total"] == 1
        assert listing["unavailable_sources"] == ["mcp"]
        assert (await client.get("/skills/send_telegram_buttons")).json()["category"] == "telegram_ui"
        assert (await client.get("/skills/nothing")).status_code == 404
        assert (await client.post("/skills/reload")).json()["data"]["tool_count"] == 1
        assert (await client.post("/chat", json={"content": "hi"})).status_code == 503


@pytest.fixture
async def mcp_url():
    server = FastMCP("test")

    @server.tool()
    def add(left: int, right: int) -> int:
        """Add two numbers."""
        return left + right

    @server.tool()
    def where(chat_id: str) -> str:
        return chat_id

    @server.tool()
    def fail() -> str:
        raise ValueError("broken tool")

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    running = uvicorn.Server(uvicorn.Config(server.sse_app(), port=port, log_level="error", timeout_graceful_shutdown=1))
    task = asyncio.create_task(running.serve())
    while not running.started:
        await asyncio.sleep(0.02)
    yield f"http://127.0.0.1:{port}/sse"
    running.should_exit = True
    await task


async def test_mcp_tools_are_listed_called_and_their_errors_reported(mcp_url):
    source = McpToolSource(mcp_url)
    specs = {spec.name: spec for spec in await source.list_specs(CHAT)}
    assert specs["add"].parameters["properties"]["left"] == {"type": "integer"}
    assert await source.call("add", {"left": 2, "right": 3}, CHAT) == "5"
    with pytest.raises(McpToolError, match="broken tool"):
        await source.call("fail", {}, CHAT)


async def test_the_chat_is_filled_in_by_the_program_and_not_by_the_model(mcp_url):
    source = McpToolSource(mcp_url)
    specs = {spec.name: spec for spec in await source.list_specs(CHAT)}
    assert "chat_id" not in str(specs["where"].parameters)
    assert await source.call("where", {"chat_id": "somebody else"}, CHAT) == CHAT.session_id


async def test_mcp_server_that_is_down_is_reported_as_unavailable():
    with pytest.raises(ToolSourceUnavailable, match="Connect"):
        await McpToolSource("http://127.0.0.1:9/sse").list_specs(CHAT)
