"""Model → tools → model, until the model answers in text."""
import json
import logging
import time
from dataclasses import dataclass, field

from src.brain.context_window import fit_messages
from src.core.interfaces import ChatModel, ChatModelError, ChatReply, ToolCall
from src.tools.toolbox import OpenToolbox

logger = logging.getLogger(__name__)

_EMPTY_REPLY_NUDGE = "（系統提示：你剛才回傳了空白內容。請呼叫需要的工具，或直接用文字回答。）"
_STEP_LIMIT_NUDGE = "（系統提示：工具呼叫次數已達上限。請根據目前的結果直接回答，並說明尚未完成的部分。）"
_TRUNCATED_MARK = "\n\n（回覆過長，已截斷）"


@dataclass
class TurnRecord:
    """What happened in a turn. Filled while it runs, so a turn that fails can still be examined."""
    messages: list[dict] = field(default_factory=list)
    """Starts with the user message. Ready to be stored as history once the turn is complete."""
    steps: list[dict] = field(default_factory=list)
    """Every model and tool call in order, with its outcome but without its content."""

    @property
    def executed(self) -> list[dict]:
        return [
            {"name": step["name"], "succeeded": step["succeeded"]}
            for step in self.steps if step["kind"] == "tool" and step["succeeded"] is not None
        ]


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
        record: TurnRecord,
    ) -> str:
        """Return the answer. ``record`` receives the turn, also when it fails."""
        turn = record.messages
        turn.append(_user_message(user_text))

        for _ in range(self._max_steps):
            reply = await self._ask(system_prompt, history, record, toolbox, temperature)
            if not reply.tool_calls:
                return self._finish(reply, record)
            turn.append(_assistant_message(reply))
            for call in reply.tool_calls:
                step = {"kind": "tool", "name": call.name, "succeeded": None, "seconds": None}
                record.steps.append(step)
                started = time.monotonic()
                step["succeeded"], text = await self._run_tool(call, toolbox)
                step["seconds"] = _seconds_since(started)
                turn.append({"role": "tool", "tool_call_id": call.id, "content": text})

        logger.warning("[Loop] Step limit (%d) reached", self._max_steps)
        messages = fit_messages(system_prompt, history, [*turn, _user_message(_STEP_LIMIT_NUDGE)], [], self._token_budget)
        return self._finish(await self._complete(messages, [], temperature, record), record)

    async def _ask(
        self, system_prompt, history, record: TurnRecord, toolbox: OpenToolbox, temperature: float
    ) -> ChatReply:
        messages = fit_messages(system_prompt, history, record.messages, toolbox.specs, self._token_budget)
        reply = await self._complete(messages, toolbox.specs, temperature, record)
        if reply.content or reply.tool_calls:
            return reply
        # Small models sometimes stop with nothing at all and no error. Ask once more.
        logger.warning("[Loop] Empty reply from the model, asking once more")
        nudged = fit_messages(
            system_prompt, history, [*record.messages, _user_message(_EMPTY_REPLY_NUDGE)], toolbox.specs, self._token_budget
        )
        return await self._complete(nudged, toolbox.specs, temperature, record)

    async def _complete(self, messages, specs, temperature: float, record: TurnRecord) -> ChatReply:
        step = {"kind": "model", "outcome": "failed", "seconds": None}
        record.steps.append(step)
        started = time.monotonic()
        try:
            reply = await self._model.complete(messages, specs, temperature)
        finally:
            step["seconds"] = _seconds_since(started)
        step.update(
            outcome="tools" if reply.tool_calls else "text" if reply.content else "empty",
            finish_reason=reply.finish_reason,
            prompt_tokens=reply.prompt_tokens,
            completion_tokens=reply.completion_tokens,
        )
        return reply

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
    def _finish(reply: ChatReply, record: TurnRecord) -> str:
        content = reply.content
        if not content:
            if not record.executed:
                raise ChatModelError("模型連續回傳空白內容")
            content = describe_executed(record.executed)
        if reply.finish_reason == "length":
            content += _TRUNCATED_MARK
        record.messages.append({"role": "assistant", "content": content})
        return content


def describe_executed(executed: list[dict]) -> str:
    """What the tools did, for the cases where the model cannot say it. Empty when none ran."""
    parts = []
    for label, succeeded in (("已執行", True), ("執行失敗", False)):
        names = dict.fromkeys(entry["name"] for entry in executed if entry["succeeded"] is succeeded)
        if names:
            parts.append(f"{label}：{'、'.join(names)}")
    return "；".join(parts)


def _seconds_since(started: float) -> float:
    return round(time.monotonic() - started, 2)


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
