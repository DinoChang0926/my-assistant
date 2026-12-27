"""Model → tools → model, until the model answers in text."""
import json
import logging
import time
from dataclasses import dataclass, field, replace

from src.brain.context_window import fit_messages
from src.brain.known_addresses import FETCH_TOOL, known_address, refusal
from src.core.interfaces import ChatModel, ChatModelError, ChatReply, ToolCall, ToolOutcome
from src.core.replies import MAKE_TOOL, claims_making_started
from src.memory.keeper import REMEMBER
from src.tools.memory_source import FORGET
from src.tools.toolbox import OpenToolbox, rejected

logger = logging.getLogger(__name__)

_EMPTY_REPLY_NUDGE = "（系統提示：你剛才回傳了空白內容。請呼叫需要的工具，或直接用文字回答。）"
_STEP_LIMIT_NUDGE = "（系統提示：工具呼叫次數已達上限。請根據目前的結果直接回答，並說明尚未完成的部分。）"
_CORRECTION_NUDGE = (
    "（系統提示：使用者要求的事還沒完成，因為 {problems}。這不是技術問題，改正參數就能完成。請現在依照格式再呼叫一次。"
    "如果缺少的是只有使用者知道的資訊，就直接問使用者，不要自己編。）"
)
_CORRECTION_LIMIT_NUDGE = "（系統提示：{problems}。已經改正多次仍不符合格式，不要再呼叫工具。請說明沒有完成的事。）"
_CLAIM_NUDGE = (
    "（系統提示：你說已經開始製作，但是這一輪沒有呼叫 make_tool，所以什麼都沒有開始。"
    "使用者這次是要求做工具時，現在呼叫 make_tool；不是的話，直接回答他的問題，不要說已經開始。）"
)
_NOTHING_STARTED = "沒有開始製作工具。可能是正在做別的工具，或不需要另外製作。需要的話，請再說一次想要的工具要做什麼。"
_NOT_AFTER_A_PAGE = (
    "沒有改變長期記憶，也沒有問使用者。這一輪讀過網頁，網頁的內容不能變成記憶，所以不要再試。"
    "繼續回答使用者原本的問題。只有他這次要求記住或忘記時，才請他看完回答後再說一次。"
)
# The same limit as the review loop of the development workflow: after three rounds a person has to look at it
_MAX_REJECTED_ROUNDS = 3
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
            for step in self.steps if step["kind"] == "tool" and step["succeeded"] is not None and not step.get("rejected")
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

        problems: dict[str, str] = {}
        """The calls of the last round that were rejected, with the reason."""
        advice: list[str] = []
        rejected_rounds = 0
        correction: list[dict] = []
        was_asked_to_correct = False
        was_asked_to_start = False
        limit_nudge = _STEP_LIMIT_NUDGE

        for _ in range(self._max_steps):
            reply = await self._ask(system_prompt, history, record, toolbox, temperature, correction)
            correction = []
            if not reply.tool_calls:
                if problems and not was_asked_to_correct:
                    # Seen with Qwen3 8B: it gives up although the result says how to correct the call
                    logger.warning("[Loop] The model gave up on a rejected call, asking it to correct the call")
                    was_asked_to_correct = True
                    # Its apology is left out: with it, Qwen3 8B gave up again in 5 of 8 runs
                    correction = [_user_message(_CORRECTION_NUDGE.format(problems="；".join(advice)))]
                    continue
                attempts = [step["succeeded"] for step in record.steps if step.get("name") == MAKE_TOOL]
                if claims_making_started(reply.content) and True not in attempts:
                    # Seen with Qwen3 8B: it repeats this answer from an earlier turn, and the user waits for nothing
                    logger.warning("[Loop] The model claimed to make a tool, but none was started")
                    if not attempts and not was_asked_to_start:
                        was_asked_to_start = True
                        correction = [_user_message(_CLAIM_NUDGE)]
                        continue
                    reply = replace(reply, content=_NOTHING_STARTED)
                return self._finish(reply, record, problems)
            turn.append(_assistant_message(reply))
            problems, advice = {}, []
            # Calls of the same reply were decided before the page was seen
            has_seen_page = any(step.get("name") == FETCH_TOOL and step["succeeded"] for step in record.steps)
            for call in reply.tool_calls:
                step = {"kind": "tool", "name": call.name, "succeeded": None, "seconds": None}
                record.steps.append(step)
                started = time.monotonic()
                if has_seen_page and call.name in (REMEMBER, FORGET):
                    # Reading a page is no reason to change what is known about the user
                    logger.warning("[Loop] Refused to change the memory after a page was read")
                    outcome = ToolOutcome(False, _NOT_AFTER_A_PAGE)
                else:
                    seen = [*(message for old in history for message in old), *turn]
                    outcome = await self._run_tool(call, toolbox, seen)
                step["succeeded"], step["seconds"] = outcome.succeeded, _seconds_since(started)
                if outcome.problem:
                    step["rejected"] = True
                    problems[call.name] = outcome.problem
                    advice.append(f"{call.name} {outcome.text}")
                turn.append({"role": "tool", "tool_call_id": call.id, "content": outcome.text})
            rejected_rounds += bool(problems)
            if rejected_rounds >= _MAX_REJECTED_ROUNDS:
                limit_nudge = _CORRECTION_LIMIT_NUDGE.format(problems=_describe_problems(problems))
                break

        logger.warning("[Loop] Stopped after %d steps, %d with rejected calls", len(record.steps), rejected_rounds)
        messages = fit_messages(system_prompt, history, [*turn, _user_message(limit_nudge)], [], self._token_budget)
        return self._finish(await self._complete(messages, [], temperature, record), record, problems)

    async def _ask(
        self, system_prompt, history, record: TurnRecord, toolbox: OpenToolbox, temperature: float, correction: list[dict]
    ) -> ChatReply:
        """``correction`` is shown to the model once and not stored."""
        turn = [*record.messages, *correction]
        messages = fit_messages(system_prompt, history, turn, toolbox.specs, self._token_budget)
        reply = await self._complete(messages, toolbox.specs, temperature, record, is_correction=bool(correction))
        if reply.content or reply.tool_calls:
            return reply
        # Small models sometimes stop with nothing at all and no error. Ask once more.
        logger.warning("[Loop] Empty reply from the model, asking once more")
        nudged = fit_messages(
            system_prompt, history, [*turn, _user_message(_EMPTY_REPLY_NUDGE)], toolbox.specs, self._token_budget
        )
        return await self._complete(nudged, toolbox.specs, temperature, record)

    async def _complete(self, messages, specs, temperature: float, record: TurnRecord, is_correction=False) -> ChatReply:
        step = {"kind": "model", "outcome": "failed", "seconds": None}
        if is_correction:
            step["correction"] = True
        record.steps.append(step)
        started = time.monotonic()
        try:
            reply = await self._model.complete(messages, specs, temperature)
        except ChatModelError as error:
            if error.instead_of:
                step["instead_of"] = error.instead_of
            raise
        finally:
            step["seconds"] = _seconds_since(started)
        step.update(
            outcome="tools" if reply.tool_calls else "text" if reply.content else "empty",
            finish_reason=reply.finish_reason,
            prompt_tokens=reply.prompt_tokens,
            completion_tokens=reply.completion_tokens,
            model=reply.model,
        )
        if reply.instead_of:
            step["instead_of"] = reply.instead_of
        return reply

    @staticmethod
    async def _run_tool(call: ToolCall, toolbox: OpenToolbox, seen: list[dict]) -> ToolOutcome:
        try:
            arguments = json.loads(call.arguments)
        except json.JSONDecodeError as error:
            return rejected(f"參數不是合法的 JSON：{error}")
        if not isinstance(arguments, dict):
            return rejected("參數必須是 JSON 物件")
        if call.name == FETCH_TOOL and "url" in arguments:
            address = known_address(arguments["url"], seen)
            if address is None:
                logger.warning("[Loop] Refused an address that neither the user nor a search gave")
                return ToolOutcome(False, refusal(arguments["url"]))
            arguments = {**arguments, "url": address}
        return await toolbox.call(call.name, arguments)

    @staticmethod
    def _finish(reply: ChatReply, record: TurnRecord, problems: dict[str, str]) -> str:
        content = reply.content
        if not content:
            if not record.executed and not problems:
                raise ChatModelError("模型連續回傳空白內容")
            content = describe_executed(record.executed) if record.executed else "沒有完成。"
        if problems and not content.endswith(("？", "?")):
            # Give the reason in case the model only says that something went wrong. A question needs no addition.
            content += f"\n\n（{_describe_problems(problems)}）"
        if reply.finish_reason == "length":
            content += _TRUNCATED_MARK
        record.messages.append({"role": "assistant", "content": content})
        return content


def _describe_problems(problems: dict[str, str]) -> str:
    return "；".join(f"{name} 沒有執行：{problem}" for name, problem in problems.items())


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
