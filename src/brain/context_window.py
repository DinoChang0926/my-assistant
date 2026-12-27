"""Keep a request inside the model's context window.

Ollama drops old messages without reporting an error when a prompt is too long, so the
request has to be cut to size here, where the cut can be chosen and logged.
"""
import json
import logging
import math

from src.core.interfaces import ChatModelError, ToolSpec
from src.utils.text import shorten

logger = logging.getLogger(__name__)

_MESSAGE_OVERHEAD_TOKENS = 8
_SHORTENED_RESULT_CHARACTERS = 300


def estimate_tokens(text: str) -> int:
    """Deliberately high estimate: one token per non-ASCII character, 0.4 per ASCII character."""
    ascii_count = sum(1 for character in text if character.isascii())
    return (len(text) - ascii_count) + math.ceil(ascii_count * 0.4)


def cut_to_tokens(text: str, tokens: int) -> str:
    """The beginning of the text, as much as fits by the same estimate."""
    spent = 0.0
    for position, character in enumerate(text):
        spent += 0.4 if character.isascii() else 1
        if spent > tokens:
            return text[:position]
    return text


def _message_tokens(message: dict) -> int:
    calls = message.get("tool_calls")
    call_tokens = estimate_tokens(json.dumps(calls, ensure_ascii=False)) if calls else 0
    return _MESSAGE_OVERHEAD_TOKENS + estimate_tokens(message.get("content") or "") + call_tokens


def _tool_tokens(tools: list[ToolSpec]) -> int:
    return sum(
        estimate_tokens(tool.name + tool.description + json.dumps(tool.parameters, ensure_ascii=False)) for tool in tools
    )


def fit_messages(
    system_prompt: str,
    history: list[list[dict]],
    current_turn: list[dict],
    tools: list[ToolSpec],
    token_budget: int,
) -> list[dict]:
    """Drop the oldest turns first, then shorten the current turn's tool results, oldest first."""
    system_message = {"role": "system", "content": system_prompt}
    remaining = token_budget - _message_tokens(system_message) - _tool_tokens(tools)

    current = [dict(message) for message in current_turn]
    current_tokens = sum(map(_message_tokens, current))
    for message in current:
        if current_tokens <= remaining:
            break
        if message["role"] == "tool":
            before = _message_tokens(message)
            message["content"] = shorten(message["content"], _SHORTENED_RESULT_CHARACTERS)
            current_tokens += _message_tokens(message) - before
    if current_tokens > remaining:
        raise ChatModelError("這則訊息加上工具說明超過模型的上下文長度，請縮短內容或調高 LLM_CONTEXT_TOKENS")
    remaining -= current_tokens

    kept: list[list[dict]] = []
    for turn in reversed(history):
        turn_tokens = sum(map(_message_tokens, turn))
        if turn_tokens > remaining:
            break
        kept.append(turn)
        remaining -= turn_tokens
    if len(kept) < len(history):
        logger.info("[Context] Left out %d older turn(s) to fit the window", len(history) - len(kept))

    return [system_message, *(message for turn in reversed(kept) for message in turn), *current]
