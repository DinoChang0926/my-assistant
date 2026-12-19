"""Model → tools → model, until the model answers in text."""
import json
import logging
from dataclasses import dataclass

from src.brain.context_window import fit_messages
from src.core.interfaces import ChatModel, ChatModelError, ChatReply, ToolCall
from src.tools.toolbox import OpenToolbox

logger = logging.getLogger(__name__)

_EMPTY_REPLY_NUDGE = "（系統提示：你剛才回傳了空白內容。請呼叫需要的工具，或直接用文字回答。）"
_STEP_LIMIT_NUDGE = "（系統提示：工具呼叫次數已達上限。請根據目前的結果直接回答，並說明尚未完成的部分。）"
_TRUNCATED_MARK = "\n\n（回覆過長，已截斷）"


@dataclass
class LoopResult:
    content: str
    messages: list[dict]
    """The complete turn, starting with the user message, ready to be stored as history."""


class AgentLoop:
    def __init__(self, model: ChatModel, context_tokens: int, max_reply_tokens: int, max_steps: int = 8):
        self._model = model
        self._token_budget = context_tokens - max_reply_tokens
        self._max_steps = max_steps

    async def run(
        self,
        system_prompt: str,
        history: list[list[dict]],
        user_text: str,
        toolbox: OpenToolbox,
        temperature: float,
        executed: list[dict],
    ) -> LoopResult:
        """``executed`` collects the tools that ran, so the caller knows them even if the turn fails."""
        turn: list[dict] = [{"role": "user", "content": user_text}]

        for _ in range(self._max_steps):
            reply = await self._ask(system_prompt, history, turn, toolbox, temperature)
            if not reply.tool_calls:
                return self._finish(reply, turn, executed)
            turn.append(_assistant_message(reply))
            for call in reply.tool_calls:
                succeeded, text = await self._run_tool(call, toolbox)
                executed.append({"name": call.name, "succeeded": succeeded})
                turn.append({"role": "tool", "tool_call_id": call.id, "content": text})

        logger.warning("[Loop] Step limit (%d) reached", self._max_steps)
        messages = fit_messages(system_prompt, history, [*turn, _user_message(_STEP_LIMIT_NUDGE)], [], self._token_budget)
        return self._finish(await self._model.complete(messages, [], temperature), turn, executed)

    async def _ask(self, system_prompt, history, turn, toolbox: OpenToolbox, temperature: float) -> ChatReply:
        messages = fit_messages(system_prompt, history, turn, toolbox.specs, self._token_budget)
        reply = await self._model.complete(messages, toolbox.specs, temperature)
        if reply.content or reply.tool_calls:
            return reply
        # Small models sometimes stop with nothing at all and no error. Ask once more.
        logger.warning("[Loop] Empty reply from the model, asking once more")
        nudged = fit_messages(
            system_prompt, history, [*turn, _user_message(_EMPTY_REPLY_NUDGE)], toolbox.specs, self._token_budget
        )
        return await self._model.complete(nudged, toolbox.specs, temperature)

    @staticmethod
    async def _run_tool(call: ToolCall, toolbox: OpenToolbox) -> tuple[bool, str]:
        try:
            arguments = json.loads(call.arguments)
        except json.JSONDecodeError as error:
            return False, f"參數不是合法的 JSON：{error}"
        if not isinstance(arguments, dict):
            return False, "參數必須是 JSON 物件"
        return await toolbox.call(call.name, arguments)

    @staticmethod
    def _finish(reply: ChatReply, turn: list[dict], executed: list[dict]) -> LoopResult:
        content = reply.content
        if not content:
            if not executed:
                raise ChatModelError("模型連續回傳空白內容")
            content = describe_executed(executed)
        if reply.finish_reason == "length":
            content += _TRUNCATED_MARK
        return LoopResult(content, [*turn, {"role": "assistant", "content": content}])


def describe_executed(executed: list[dict]) -> str:
    """What the tools did, for the cases where the model cannot say it. Empty when none ran."""
    parts = []
    for label, succeeded in (("已執行", True), ("執行失敗", False)):
        names = dict.fromkeys(entry["name"] for entry in executed if entry["succeeded"] is succeeded)
        if names:
            parts.append(f"{label}：{'、'.join(names)}")
    return "；".join(parts)


def _user_message(text: str) -> dict:
    return {"role": "user", "content": text}


def _assistant_message(reply: ChatReply) -> dict:
    return {
        "role": "assistant",
        "content": reply.content,
        "tool_calls": [
            {"id": call.id, "type": "function", "function": {"name": call.name, "arguments": _valid_json(call.arguments)}}
            for call in reply.tool_calls
        ],
    }


def _valid_json(arguments: str) -> str:
    """Keep the history valid: a server may parse earlier calls again."""
    try:
        json.loads(arguments)
    except json.JSONDecodeError:
        return "{}"
    return arguments
