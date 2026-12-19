"""Stand-ins for the model and the tool sources, so tests need no network."""
import copy
import json

from src.core.interfaces import ChatModel, ChatReply, ToolCall, ToolSource, ToolSourceUnavailable, ToolSpec


class ScriptedChatModel(ChatModel):
    """Returns prepared replies in order and records every request. An exception in the script is raised."""

    def __init__(self, *script):
        self._script = list(script)
        self.requests: list[dict] = []

    async def complete(self, messages, tools, temperature):
        self.requests.append({"messages": copy.deepcopy(messages), "tools": [tool.name for tool in tools]})
        step = self._script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def says(text: str, finish_reason: str = "stop") -> ChatReply:
    return ChatReply(text, finish_reason=finish_reason)


def calls(name: str, arguments=None, raw: str | None = None, call_id: str = "call_1") -> ChatReply:
    return ChatReply("", [ToolCall(call_id, name, raw if raw is not None else json.dumps(arguments or {}))], "tool_calls")


class FakeToolSource(ToolSource):
    label = "fake"

    def __init__(self, label="fake", available=True, schemas=None, **results):
        self.label = label
        self.available = available
        self.schemas = schemas or {}
        self.results = results
        self.received: list[tuple[str, dict]] = []

    async def list_specs(self, context):
        if not self.available:
            raise ToolSourceUnavailable("connection refused")
        anything = {"type": "object", "properties": {}}
        return [ToolSpec(name, f"does {name}", self.schemas.get(name, anything)) for name in self.results]

    async def call(self, name, arguments, context):
        self.received.append((name, arguments))
        result = self.results[name]
        if isinstance(result, Exception):
            raise result
        return result
