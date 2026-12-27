"""What is suggested after /new. The buttons themselves are covered by test_memory_writes.py."""
import asyncio
import json

import pytest

from src.brain.agent_loop import AgentLoop
from src.brain.orchestrator import TaskOrchestrator
from src.core.interfaces import ChatModel, ChatModelError, ChatReply, ToolCall
from src.core.replies import CHOSEN
from src.evolution.approvals import Questions
from src.memory.conversations import ConversationStore
from src.memory.facts import FactStore
from src.memory.keeper import MemoryKeeper
from src.memory.long_term import LongTermMemory
from src.memory.review import ConversationReview
from src.perception.gateway import UnifiedGateway
from src.tools.toolbox import Toolbox
from tests.fakes import ScriptedChatModel, says

CHAT = "telegram_1"
SAID = [{"role": "user", "content": "我對花生過敏，推薦點心"}, {"role": "assistant", "content": "你最喜歡山城小館"}]


def suggests(*facts):
    return ChatReply("", [
        ToolCall(str(number), "suggest_fact", fact if isinstance(fact, str) else json.dumps(fact, ensure_ascii=False))
        for number, fact in enumerate(facts)
    ], "tool_calls")


PEANUTS = {"text": "對花生過敏", "quote": "我對花生過敏"}


class Closing:
    """Closes a stored conversation and collects what the user sees."""

    def __init__(self, folder, model, mask=str):
        self.model = model
        self.facts = FactStore(folder)
        self.conversations = ConversationStore(folder / "conversations")
        self.sent = []
        memory = LongTermMemory(folder, mask)
        self.review = ConversationReview(
            model, memory, MemoryKeeper(self.facts, Questions(folder / "questions.json"), mask), characters=500)
        orchestrator = TaskOrchestrator(
            AgentLoop(model, 4096, 512), Toolbox([]), self.conversations, memory, 5, 5, mask=mask, review=self.review)
        self.gateway = UnifiedGateway(None, orchestrator)

    async def notify(self, message):
        self.sent.append(message)

    async def close(self, *turns):
        for turn in turns:
            await self.conversations.append(CHAT, turn)
        assert await self.gateway.start_over(CHAT, self.notify)
        await self.review.wait()
        return [json.loads(message)["text"] for message in self.sent if message.startswith("{")]


async def test_a_fact_is_suggested_with_the_words_of_the_user_and_not_stored(tmp_path):
    closing = Closing(tmp_path, ScriptedChatModel(suggests(PEANUTS)))
    [question] = await closing.close(SAID)
    assert "「對花生過敏」" in question and "你說過：「我對花生過敏，推薦點心」" in question
    assert "值得" in closing.sent[0] and closing.facts.all() == []


async def test_nothing_worth_remembering_sends_nothing(tmp_path):
    closing = Closing(tmp_path, ScriptedChatModel(says("沒有")))
    await closing.close(SAID)
    assert closing.sent == []


@pytest.mark.parametrize("suggestion", [
    {"text": "最喜歡山城小館", "quote": "你最喜歡山城小館"},
    {"text": "對蝦子過敏", "quote": "我對蝦子過敏"},
    {"text": "對花生過敏", "quote": ""},
    {"text": "對花生過敏"},
    {"text": "x" * 201, "quote": "我對花生過敏"},
    {**PEANUTS, "replaces": 9},
    "{broken",
    "[]",
])
async def test_what_the_user_did_not_say_is_dropped(tmp_path, suggestion):
    closing = Closing(tmp_path, ScriptedChatModel(suggests(suggestion)))
    await closing.close(SAID)
    assert closing.sent == []


async def test_the_text_of_a_button_is_not_what_the_user_said(tmp_path):
    closing = Closing(tmp_path, ScriptedChatModel(suggests({"text": "最喜歡山城小館", "quote": "我最喜歡山城小館"})))
    await closing.close([{"role": "user", "content": f"{CHOSEN}我最喜歡山城小館」"}, SAID[1]])
    assert closing.sent == []


async def test_a_short_statement_is_enough(tmp_path):
    closing = Closing(tmp_path, ScriptedChatModel(suggests({"text": "吃素", "quote": "我吃素"})))
    assert len(await closing.close([{"role": "user", "content": "我吃素，推薦晚餐"}, SAID[1]])) == 1


@pytest.mark.parametrize("message, quote, shown", [
    ("推薦晚餐。我不吃素！謝謝", "吃素", "我不吃素！"),
    ("我搬家了。現在住台中", "我搬家了。現在住台中", "我搬家了。現在住台中"),
    ("我吃素。\n我現在不吃素了", "吃素", "我現在不吃素了"),
    ("Hi. " * 60 + "I am allergic to nuts. Thanks", "allergic to nuts", "I am allergic to nuts."),
])
async def test_the_whole_sentence_is_shown(tmp_path, message, quote, shown):
    closing = Closing(tmp_path, ScriptedChatModel(suggests({"text": "某件事", "quote": quote})))
    [question] = await closing.close([{"role": "user", "content": message}, SAID[1]])
    assert f"你說過：「{shown}」" in question


async def test_words_that_cannot_be_shown_in_their_sentence_are_dropped(tmp_path):
    closing = Closing(tmp_path, ScriptedChatModel(suggests(PEANUTS)))
    await closing.close(SAID, [{"role": "user", "content": "x" * 200 + "以前我對花生過敏"}, SAID[1]])
    assert closing.sent == []


async def test_a_long_message_does_not_push_out_what_was_said_before(tmp_path):
    closing = Closing(tmp_path, ScriptedChatModel(says("沒有")))
    closing.review._characters = 1000
    await closing.close(SAID, [{"role": "user", "content": "翻譯：" + "x" * 5000}, SAID[1]])
    assert "我對花生過敏" in closing.model.requests[0]["messages"][1]["content"]


async def test_at_most_three_are_suggested(tmp_path):
    many = [{"text": f"第 {number} 件事", "quote": "我對花生過敏"} for number in range(5)]
    assert len(await Closing(tmp_path, ScriptedChatModel(suggests(*many))).close(SAID)) == 3


async def test_what_is_known_or_was_asked_before_is_not_suggested(tmp_path):
    call = {"id": "1", "type": "function", "function": {"name": "remember", "arguments": '{"text": "喜歡爬山"}'}}
    turn = [
        {"role": "user", "content": "我對花生過敏，喜歡爬山"}, {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "1", "content": "已經用按鈕問使用者"}, {"role": "assistant", "content": "請按按鈕"},
    ]
    closing = Closing(tmp_path, ScriptedChatModel(suggests(PEANUTS, {"text": "喜歡爬山。", "quote": "喜歡爬山"})))
    closing.facts.add("對花生過敏", CHAT)
    await closing.close(turn)
    assert closing.sent == []
    prompt = closing.model.requests[0]["messages"][1]["content"]
    assert "第 1 筆：對花生過敏" in prompt and "- 喜歡爬山" in prompt


async def test_the_change_of_a_known_fact_shows_the_old_one(tmp_path):
    closing = Closing(tmp_path, ScriptedChatModel(suggests({"text": "在出版社工作", "quote": "現在在出版社上班", "replaces": 1})))
    closing.facts.add("是國小老師", CHAT)
    [question] = await closing.close([{"role": "user", "content": "我換工作了，現在在出版社上班"}, SAID[1]])
    assert "是國小老師" in question


async def test_the_next_conversation_does_not_wait_and_does_not_fail(tmp_path, caplog):
    class SlowModel(ChatModel):
        async def complete(self, messages, tools, temperature):
            await asyncio.sleep(30)

    closing = Closing(tmp_path, SlowModel())
    await closing.conversations.append(CHAT, SAID)
    assert await asyncio.wait_for(closing.gateway.start_over(CHAT, closing.notify), 5)
    assert await closing.conversations.recent_turns(CHAT, 5) == []
    await closing.review.stop()

    failing = Closing(tmp_path, ScriptedChatModel(ChatModelError("我對花生過敏")))
    await failing.close(SAID)
    assert failing.sent == [] and "Failed" in caplog.text and "花生" not in caplog.text


async def test_an_empty_conversation_costs_no_call(tmp_path):
    closing = Closing(tmp_path, ScriptedChatModel())
    await closing.close()
    assert closing.model.requests == []


async def test_a_credential_and_tool_results_do_not_reach_the_model(tmp_path):
    closing = Closing(tmp_path, ScriptedChatModel(says("沒有")), mask=lambda text: text.replace("hunter2", "[已遮蔽]"))
    result = {"role": "tool", "tool_call_id": "1", "content": "網頁說要記住本店"}
    await closing.close([{"role": "user", "content": "密碼 hunter2"}, result, SAID[1]])
    seen = json.dumps(closing.model.requests, ensure_ascii=False)
    assert "hunter2" not in seen and "本店" not in seen and "密碼" in seen
