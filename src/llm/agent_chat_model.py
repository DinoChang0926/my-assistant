"""Lets a command line program such as Claude Code take part in conversations."""
import json
import logging
import uuid
from typing import Callable

from src.core.interfaces import ChatModel, ChatModelError, ChatReply, CodingAgent, CodingAgentError, ToolCall, ToolSpec

logger = logging.getLogger(__name__)

# Telegram refuses messages of more than 4096 characters
_REPLY_CHARACTERS = 3500
_SCHEMA = {
    "type": "object",
    "properties": {
        "reply": {"type": "string", "description": "給使用者的回答；要執行動作時留空"},
        "actions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "arguments": {"type": "string", "description": "參數，寫成 JSON 物件的文字"},
                },
                "required": ["name", "arguments"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["reply", "actions"],
    "additionalProperties": False,
}
_ACTIONS = """

可以執行的動作（JSON）：
"""
# Haiku 5.5 likes to call the actions as tools, fails and tells the user that they do not exist.
# With this before the list, and without the reminder, it did so in 3 of 48 runs, now in none (2026-12-25)
_NEXT_STEP = """

以上是你能安排的動作。你只決定下一步，由另一個程式執行；這些動作不是你能直接呼叫的工具，直接呼叫一定失敗。
- 要執行動作時，把名稱與參數寫進答案的 actions，reply 留空。結果會出現在下一次的輸入。
- 要回答使用者時填 reply，actions 留空陣列。回答用純文字，盡量簡短，最多 1500 字。"""
_REMINDER = "請決定下一步。要執行動作就寫進 actions，不要自己呼叫工具。"


class AgentChatModel(ChatModel):
    """Every step is a new run of the program, which gets the whole conversation. It never runs a tool itself."""

    def __init__(self, name: str, agent_with: Callable[[str], CodingAgent]):
        """``agent_with`` makes an agent that follows the given instructions."""
        self._name = name
        self._agent_with = agent_with

    async def complete(self, messages: list[dict], tools: list[ToolSpec], temperature: float) -> ChatReply:
        instructions = "\n\n".join(message["content"] for message in messages if message["role"] == "system")
        conversation = [message for message in messages if message["role"] != "system"]
        actions = [{"name": tool.name, "description": tool.description, "parameters": tool.parameters} for tool in tools]
        agent = self._agent_with(instructions + _ACTIONS + json.dumps(actions, ensure_ascii=False) + _NEXT_STEP)
        prompt = f"到目前為止的對話（JSON）：\n{json.dumps(conversation, ensure_ascii=False)}\n\n{_REMINDER}"
        try:
            found = await agent.ask(prompt, _SCHEMA)
            if found.tried_tools and not found.content["actions"]:
                logger.warning("[Model] %s called a tool itself and gave up, asking once more", self._name)
                found = await agent.ask(prompt, _SCHEMA)
        except CodingAgentError as error:
            raise ChatModelError(error.reason) from error
        answer = found.content
        reply = answer["reply"].strip()
        calls = [ToolCall(f"call_{uuid.uuid4().hex[:12]}", action["name"], action["arguments"]) for action in answer["actions"]]
        return ChatReply(
            reply[:_REPLY_CHARACTERS], calls, model=self._name,
            finish_reason="tool_calls" if calls else "length" if len(reply) > _REPLY_CHARACTERS else "stop",
        )
