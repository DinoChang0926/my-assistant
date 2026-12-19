"""Turns a stored turn into what the inspector page shows."""
from src.memory.turns import tool_calls_of


def describe_turn(turn: dict) -> dict:
    messages = turn.get("messages") or turn.get("failed_messages") or []
    calls = tool_calls_of(turn)
    if "steps" in turn:
        remaining = iter(calls)
        steps = [next(remaining, step) if step["kind"] == "tool" else step for step in turn["steps"]]
    else:
        steps = [{"kind": "tool", **call} for call in calls]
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


def _is_problem(step: dict) -> bool:
    if step["kind"] == "tool":
        return step["succeeded"] is not True
    return step["outcome"] in ("empty", "failed") or step.get("finish_reason") == "length"
