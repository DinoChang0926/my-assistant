"""Reads the tool calls out of a stored turn."""
from itertools import zip_longest

# Turns stored before steps were recorded only have the text of the result
_FAILURE_MARKS = ("工具執行失敗", "參數不是合法", "參數必須是", "沒有名為", '{"status":"error"')


def tool_calls_of(turn: dict) -> list[dict]:
    """Every call with name, arguments, result and outcome. Paired by position, because servers may repeat call ids."""
    messages = turn.get("messages") or turn.get("failed_messages") or []
    calls = [call["function"] for message in messages for call in message.get("tool_calls") or []]
    results = [message["content"] for message in messages if message["role"] == "tool"]
    found = [
        {"name": call["name"], "arguments": call["arguments"], "result": result, "succeeded": not _looks_failed(result)}
        for call, result in zip_longest(calls, results[:len(calls)], fillvalue="")
    ]
    if "steps" in turn:
        steps = [step for step in turn["steps"] if step["kind"] == "tool"]
        found = [{**call, **step} for call, step in zip(found, steps)]
    return found


def without_failed_calls(turn: dict) -> list[dict]:
    """The messages of a complete turn as history. A small model copies a failed call it can see, mistakes included."""
    outcomes = [call["succeeded"] is True for call in tool_calls_of(turn)]
    for_calls, for_results = iter(outcomes), iter(outcomes)
    kept = []
    for message in turn["messages"]:
        if message["role"] == "tool":
            if next(for_results, True):
                kept.append(message)
        elif message.get("tool_calls"):
            calls = [call for call in message["tool_calls"] if next(for_calls, True)]
            if calls:
                kept.append({**message, "tool_calls": calls})
            elif message.get("content"):
                kept.append({"role": message["role"], "content": message["content"]})
        else:
            kept.append(message)
    return kept


def _looks_failed(result: str) -> bool:
    return result.startswith(_FAILURE_MARKS) or "".join(result[:60].split()).startswith(_FAILURE_MARKS)
