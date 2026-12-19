import pytest

from src.brain.context_window import estimate_tokens, fit_messages
from src.core.interfaces import ChatModelError


def turn(text):
    return [{"role": "user", "content": text}, {"role": "assistant", "content": "ok"}]


def test_everything_is_kept_when_it_fits():
    messages = fit_messages("system", [turn("one"), turn("two")], [{"role": "user", "content": "now"}], [], 1000)
    assert [message["content"] for message in messages] == ["system", "one", "ok", "two", "ok", "now"]


def test_oldest_turns_are_dropped_whole():
    messages = fit_messages("system", [turn("舊" * 200), turn("new")], [{"role": "user", "content": "now"}], [], 150)
    assert [message["content"] for message in messages] == ["system", "new", "ok", "now"]


def test_tool_results_are_shortened_before_giving_up():
    current = [
        {"role": "user", "content": "now"},
        {"role": "tool", "tool_call_id": "a", "content": "資" * 2000},
    ]
    messages = fit_messages("system", [], current, [], 500)
    assert "已截斷" in messages[-1]["content"]
    assert len(current[1]["content"]) == 2000  # the caller's copy stays complete


def test_a_message_that_cannot_fit_is_an_error_instead_of_a_silent_cut():
    with pytest.raises(ChatModelError):
        fit_messages("system", [], [{"role": "user", "content": "長" * 2000}], [], 500)


def test_estimate_counts_chinese_characters_fully():
    assert estimate_tokens("你好") == 2
    assert estimate_tokens("a" * 10) == 4
