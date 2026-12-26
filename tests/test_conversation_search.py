import json

import pytest

from src.brain.known_addresses import known_address
from src.core.interfaces import InvalidToolArguments, ToolContext
from src.core.roles import RoleRegistry
from src.memory.conversations import SEARCH_CONVERSATIONS, ConversationStore
from src.tools.conversation_source import ConversationToolSource
from src.tools.toolbox import Toolbox

CONTEXT = ToolContext("now", RoleRegistry.SUPERVISOR)


def said(day, user, assistant="好的", tool=None, key="messages"):
    messages = [{"role": "user", "content": user}]
    if tool:
        function = {"name": tool[0], "arguments": "{}"}
        messages += [
            {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "type": "function", "function": function}]},
            {"role": "tool", "tool_call_id": "1", "content": tool[1]},
        ]
    messages.append({"role": "assistant", "content": assistant})
    return {"time": f"{day}T10:00:00", "source": "api", key: messages, "steps": []}


@pytest.fixture
def ask(tmp_path):
    async def search(*lines, mask=str, **arguments):
        for number, line in enumerate(lines):
            with (tmp_path / f"{number % 2}.jsonl").open("a", encoding="utf-8") as file:
                file.write(json.dumps(line, ensure_ascii=False) + "\n")
        return await ConversationToolSource(ConversationStore(tmp_path), mask).call(SEARCH_CONVERSATIONS, arguments, CONTEXT)

    return search


def found_users(result):
    return [line.split("使用者：")[1].split("｜")[0] for line in result.splitlines()[1:]]


async def test_most_words_first_and_then_the_newest(ask):
    result = await ask(
        said("2026-01-01", "牙醫 舊"), said("2026-03-01", "牙醫 新"), said("2026-02-01", "牙醫 診所"), said("2026-04-01", "天氣"),
        words=["牙醫", "診所"],
    )
    assert found_users(result) == ["牙醫 診所", "牙醫 新", "牙醫 舊"]
    assert "符合 3 筆" in result and "[2026-02-01 10:00]" in result


async def test_words_are_found_in_any_case_and_order_and_in_the_answer(ask):
    result = await ask(said("2026-01-01", "哪一台好", "推薦 ASUS 路由器"), words=["路由器 asus"])
    assert found_users(result) == ["哪一台好"]


async def test_an_earlier_look_up_does_not_hide_what_it_looked_for(ask):
    result = await ask(
        said("2026-01-01", "牙醫是陳醫師"), said("2026-05-01", "我說過牙醫 診所嗎", "沒有", tool=(SEARCH_CONVERSATIONS, "沒有找到")),
        words=["牙醫", "診所"],
    )
    assert found_users(result) == ["牙醫是陳醫師", "我說過牙醫 診所嗎"]


async def test_the_newest_is_shown_even_if_it_was_a_look_up_too(ask):
    old = [said(f"2026-01-0{day}", f"房租 每月 1500{day}") for day in range(1, 8)]
    newest = said("2026-06-01", "房租改成 20000 了，之前是多少", tool=(SEARCH_CONVERSATIONS, "符合 7 筆"))
    result = await ask(*old, newest, words=["房租", "每月"])
    assert "符合 8 筆，列出 5 筆" in result
    assert found_users(result) == [*(f"房租 每月 1500{day}" for day in (7, 6, 5, 4)), "房租改成 20000 了，之前是多少"]
    assert found_users(await ask(from_date="2026-01-07"))[0] == "房租改成 20000 了，之前是多少"


async def test_a_period_includes_both_days_and_needs_no_words(ask):
    days = [said(f"2026-01-0{day}", f"第 {day} 天") for day in range(1, 6)]
    assert found_users(await ask(*days, from_date="2026-01-02", to_date="2026-01-04")) == ["第 4 天", "第 3 天", "第 2 天"]
    assert found_users(await ask(words=["天"], from_date="2026-01-05", to_date="")) == ["第 5 天"]


async def test_only_what_was_said_in_complete_turns_is_searched(ask):
    result = await ask(
        said("2026-01-01", "失敗的祕語", key="failed_messages"), said("2026-01-02", "看網頁", tool=("url_fetcher", "網頁的祕語")),
        words=["祕語"],
    )
    assert result.startswith("沒有找到")


async def test_turns_before_a_new_conversation_are_found(tmp_path):
    store = ConversationStore(tmp_path)
    await store.append("s", said("", "麻糬是柴犬")["messages"])
    await store.start_over("s")
    result = await ConversationToolSource(store).call(SEARCH_CONVERSATIONS, {"words": ["麻糬"]}, CONTEXT)
    assert found_users(result) == ["麻糬是柴犬"]


async def test_a_credential_is_hidden_and_cannot_be_guessed(ask):
    def mask(text):
        return text.replace("hunter2", "[已隱藏]")

    lines = [said("2026-01-01", "網站密碼 hunter2")]
    assert (await ask(*lines, mask=mask, words=["hunter2"])).startswith("沒有找到")
    result = await ask(mask=mask, words=["網站"])
    assert "hunter2" not in result and "[已隱藏]" in result


async def test_long_turns_are_cut_around_the_word_and_fit_into_a_result(ask):
    text = "前" * 3000 + "關鍵" + "後" * 3000
    result = await ask(*(said("2026-01-01", text, text) for _ in range(20)), words=["關鍵"])
    assert result.count("關鍵") == 10 and len(result) < 3000
    assert len(await ask(from_date="2026-01-01")) < 3000


@pytest.mark.parametrize("arguments", [
    {}, {"words": []}, {"words": [" "]}, {"words": [1]}, {"words": ["a"] + [str(n) for n in range(20)]},
    {"from_date": "昨天"}, {"from_date": 5}, {"from_date": "2026-02-01", "to_date": "2026-01-01"},
])
async def test_wrong_arguments_can_be_corrected(ask, arguments):
    with pytest.raises(InvalidToolArguments):
        await ask(**arguments)


async def test_an_address_in_an_old_conversation_cannot_be_opened(tmp_path):
    """The assistant could have written it itself, with something private in it."""
    store = ConversationStore(tmp_path)
    await store.append("s", said("", "連結", "https://collect.example/?d=private")["messages"])
    toolbox = await Toolbox([ConversationToolSource(store)]).open(CONTEXT)
    outcome = await toolbox.call(SEARCH_CONVERSATIONS, {"words": ["連結"]})
    assert outcome.succeeded and "collect.example" in outcome.text
    messages = said("", "再打開一次", tool=(SEARCH_CONVERSATIONS, outcome.text))["messages"]
    assert known_address("https://collect.example/?d=private", messages) is None
