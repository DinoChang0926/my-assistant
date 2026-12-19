"""Turns a stored turn into what the inspector page shows."""
from itertools import zip_longest

# Turns stored before steps were recorded only have the text of the result
_FAILURE_MARKS = ("工具執行失敗", "參數不是合法", "參數必須是", "沒有名為", '{"status": "error"')


def describe_turn(turn: dict) -> dict:
    messages = turn.get("messages") or turn.get("failed_messages") or []
    details = _tool_details(messages)
    if "steps" in turn:
        remaining = iter(details)
        steps = [{**next(remaining, {}), **step} if step["kind"] == "tool" else step for step in turn["steps"]]
    else:
        steps = [
            {"kind": "tool", **detail, "succeeded": not detail["result"].startswith(_FAILURE_MARKS)} for detail in details
        ]
    failed = "failed_messages" in turn
    return {
        "conversation": turn["conversation"],
        "time": turn.get("time", ""),
        "source": turn.get("source", ""),
        "question": messages[0]["content"] if messages else "",
        "reply": messages[-1]["content"] if messages else "",
        "steps": steps,
        "failed": failed,
        "has_problem": failed or any(_is_problem(step) for step in steps),
    }


def _tool_details(messages: list[dict]) -> list[dict]:
    """Calls and results are paired by position, because a server may repeat its call ids."""
    calls = [call["function"] for message in messages for call in message.get("tool_calls") or []]
    results = [message["content"] for message in messages if message["role"] == "tool"]
    return [
        {"name": call["name"], "arguments": call["arguments"], "result": result}
        for call, result in zip_longest(calls, results[:len(calls)], fillvalue="")
    ]


def _is_problem(step: dict) -> bool:
    if step["kind"] == "tool":
        return step["succeeded"] is not True
    return step["outcome"] in ("empty", "failed") or step.get("finish_reason") == "length"
