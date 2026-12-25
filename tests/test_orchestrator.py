import asyncio
import json
from types import SimpleNamespace

import pytest

from src.brain.agent_loop import AgentLoop
from src.brain.orchestrator import TaskOrchestrator
from src.brain.router import IntentClassifier
from src.core.events import AgentEvent, InputSource
from src.core.interfaces import ChatModel, ChatModelError
from src.core.replies import MAKING_STARTED
from src.memory.conversations import ConversationStore
from src.memory.long_term import LongTermMemory
from src.perception.gateway import UnifiedGateway
from src.perception.telegram_bot import TelegramBot
from src.perception.turn_view import describe_turn
from src.tools.toolbox import Toolbox
from tests.fakes import FakeToolSource, ScriptedChatModel, calls, says


def build(tmp_path, model, *sources, timeout=5.0):
    return TaskOrchestrator(
        loop=AgentLoop(model, context_tokens=4096, max_reply_tokens=512),
        toolbox=Toolbox(list(sources)),
        conversations=ConversationStore(tmp_path / "conversations"),
        memory=LongTermMemory(tmp_path),
        max_turns=5,
        turn_timeout_seconds=timeout,
    )


async def send(orchestrator, text, session_id="telegram_1"):
    event = AgentEvent(event_id="e", source=InputSource.API, session_id=session_id, content=text)
    return await orchestrator.execute(event, await IntentClassifier().route(event))


async def test_the_next_turn_sees_the_previous_one_after_a_restart(tmp_path):
    await send(build(tmp_path, ScriptedChatModel(says("你好"))), "我是小明")
    model = ScriptedChatModel(says("小明"))
    response = await send(build(tmp_path, model), "我是誰")
    assert [message["content"] for message in model.requests[0]["messages"][1:]] == ["我是小明", "你好", "我是誰"]
    assert response.metadata == {"session_id": "telegram_1"}


async def test_a_tool_added_between_turns_is_usable_in_the_same_conversation(tmp_path):
    source = FakeToolSource(first="1")
    model = ScriptedChatModel(says("ok"), calls("second"), says("done"))
    orchestrator = build(tmp_path, model, source)
    await send(orchestrator, "one")
    source.results["second"] = "2"
    response = await send(orchestrator, "two")
    assert response.tool_calls == [{"name": "second", "succeeded": True}]


async def test_unreachable_tools_do_not_stop_the_conversation(tmp_path):
    model = ScriptedChatModel(says("可以聊天"))
    response = await send(build(tmp_path, model, FakeToolSource("mcp", available=False)), "嗨")
    assert response.content == "可以聊天"
    assert "連不上" in model.requests[0]["messages"][0]["content"]


async def test_each_finished_turn_is_written_to_the_event_log(tmp_path):
    await send(build(tmp_path, ScriptedChatModel(says("晴天"))), "天氣")
    assert "天氣" in json.loads((tmp_path / "event_log.json").read_text("utf-8"))[0]["value"]


async def test_the_answer_of_a_failing_server_is_not_logged(tmp_path, caplog):
    await send(build(tmp_path, ScriptedChatModel(ChatModelError("HTTP 400: hunter2"))), "嗨")
    assert "failed" in caplog.text and "hunter2" not in caplog.text


async def test_a_failed_turn_is_reported_and_does_not_become_history(tmp_path):
    response = await send(build(tmp_path, ScriptedChatModel(ChatModelError("無法連線到模型服務"))), "嗨")
    assert "無法連線到模型服務" in response.content
    model = ScriptedChatModel(says("好"))
    await send(build(tmp_path, model), "再試一次")
    assert [message["content"] for message in model.requests[0]["messages"][1:]] == ["再試一次"]


async def stored_turns(tmp_path):
    return [describe_turn(turn) for turn in await ConversationStore(tmp_path / "conversations").all_turns(10)]


async def test_every_step_of_a_turn_can_be_examined(tmp_path):
    model = ScriptedChatModel(says(""), calls("send", {"to": "a"}), calls("save", {"b": 1}), says("抱歉"))
    await send(build(tmp_path, model, FakeToolSource(send=RuntimeError("offline"), save="ok")), "寄信")
    [turn] = await stored_turns(tmp_path)
    assert (turn["question"], turn["reply"], turn["source"]) == ("寄信", "抱歉", "api")
    assert not turn["failed"] and turn["has_problem"]
    outcomes = [step.get("outcome", step.get("succeeded")) for step in turn["steps"]]
    assert outcomes == ["empty", "tools", False, "tools", True, "text"]
    assert all(step["seconds"] >= 0 for step in turn["steps"])
    failure, success = turn["steps"][2], turn["steps"][4]
    assert failure["arguments"] == '{"to": "a"}' and "offline" in failure["result"]
    assert success["arguments"] == '{"b": 1}' and success["result"] == "ok"


async def test_a_failed_turn_can_be_examined(tmp_path):
    reason = "模型服務回傳 400：最多 8192 tokens"
    model = ScriptedChatModel(calls("create_event"), ChatModelError(reason))
    await send(build(tmp_path, model, FakeToolSource(create_event="ok")), "建立行程")
    [turn] = await stored_turns(tmp_path)
    assert turn["failed"] and turn["question"] == "建立行程" and reason in turn["reply"]
    assert [step.get("outcome", step.get("succeeded")) for step in turn["steps"]] == ["tools", True, "failed"]


async def test_a_tool_that_was_still_running_is_shown_as_interrupted(tmp_path):
    class SlowSource(FakeToolSource):
        async def call(self, name, arguments, context):
            await asyncio.sleep(30)

    response = await send(build(tmp_path, ScriptedChatModel(calls("slow")), SlowSource(slow=""), timeout=0.1), "嗨")
    assert response.tool_calls == []
    [turn] = await stored_turns(tmp_path)
    assert turn["failed"] and turn["steps"][-1]["name"] == "slow" and turn["steps"][-1]["succeeded"] is None


async def test_an_unexpected_error_can_be_examined_and_is_still_raised(tmp_path):
    with pytest.raises(KeyError):
        await send(build(tmp_path, ScriptedChatModel(KeyError("bug"))), "嗨")
    [turn] = await stored_turns(tmp_path)
    assert turn["failed"] and "KeyError" in turn["reply"]


async def test_the_failure_is_explained_even_if_it_cannot_be_stored(tmp_path, caplog):
    (tmp_path / "conversations").write_text("a file where the directory should be")
    response = await send(build(tmp_path, ScriptedChatModel(ChatModelError("連線中斷"))), "嗨")
    assert "連線中斷" in response.content and "was not stored" in caplog.text


async def test_a_password_in_a_failed_turn_is_not_stored(tmp_path):
    await send(build(tmp_path, ScriptedChatModel(ChatModelError("HTTP 400: hunter2"))), "記住密碼 hunter2")
    written = "".join(path.read_text("utf-8") for path in tmp_path.rglob("*") if path.is_file())
    assert "沒有保存" in written and "hunter2" not in written


async def test_a_memo_is_saved_even_when_the_model_is_down(tmp_path):
    response = await send(build(tmp_path, ScriptedChatModel(ChatModelError("down"))), "新增備忘錄：買牛奶")
    assert "買牛奶" in response.content
    assert "買牛奶" in (tmp_path / "local_memory.json").read_text("utf-8")


async def test_a_turn_that_takes_too_long_is_stopped(tmp_path):
    class SlowModel(ChatModel):
        async def complete(self, messages, tools, temperature):
            await asyncio.sleep(30)

    assert "時間過長" in (await send(build(tmp_path, SlowModel(), timeout=0.05), "嗨")).content


async def test_an_interrupted_turn_tells_what_was_already_done(tmp_path):
    model = ScriptedChatModel(calls("create_event"), ChatModelError("連線中斷"))
    response = await send(build(tmp_path, model, FakeToolSource(create_event="ok")), "建立行程")
    assert "連線中斷" in response.content and "已執行：create_event" in response.content
    assert response.tool_calls == [{"name": "create_event", "succeeded": True}]
    assert response.metadata["failed"] is True


async def test_a_claim_to_have_started_a_tool_is_checked(tmp_path):
    source = FakeToolSource(make_tool="started")
    model = ScriptedChatModel(says(MAKING_STARTED), calls("make_tool"), says(MAKING_STARTED))
    response = await send(build(tmp_path, model, source), "做一個工具")
    assert response.content == MAKING_STARTED and response.tool_calls == [{"name": "make_tool", "succeeded": True}]
    assert "沒有呼叫 make_tool" in model.requests[1]["messages"][-1]["content"]


async def test_a_repeated_claim_is_not_passed_on(tmp_path):
    model = ScriptedChatModel(says(MAKING_STARTED), says("開始準備了。"))
    response = await send(build(tmp_path, model, FakeToolSource(make_tool="started")), "做一個工具")
    assert response.content.startswith("沒有開始製作工具")


async def test_a_refused_tool_is_not_reported_as_started(tmp_path):
    model = ScriptedChatModel(calls("make_tool"), says(MAKING_STARTED))
    response = await send(build(tmp_path, model, FakeToolSource(make_tool={"status": "error"})), "做一個工具")
    assert response.content.startswith("沒有開始製作工具") and len(model.requests) == 2


async def test_new_in_telegram_starts_without_history_but_not_during_a_turn(tmp_path):
    sent, answering, may_answer = [], asyncio.Event(), asyncio.Event()

    async def send_message(chat_id, text):
        sent.append(text)

    class SlowModel(ScriptedChatModel):
        async def complete(self, *request):
            answering.set()
            await may_answer.wait()
            return await super().complete(*request)

    model = SlowModel(says("first"), says("second"))
    gateway = UnifiedGateway(IntentClassifier(), build(tmp_path, model))
    bot = TelegramBot(gateway)
    update, context = SimpleNamespace(effective_chat=SimpleNamespace(id=1)), SimpleNamespace(bot=SimpleNamespace(send_message=send_message))

    def ask(text):
        return gateway.process(AgentEvent(event_id="e", source=InputSource.TELEGRAM, session_id="telegram_1", content=text))

    running = asyncio.create_task(ask("one"))
    await answering.wait()
    await bot.handle_new(update, context)
    assert "還沒有清空" in sent[-1]
    may_answer.set()
    await running
    await bot.handle_new(update, context)
    assert "已經重新開始" in sent[-1]
    await ask("two")
    assert [message["content"] for message in model.requests[1]["messages"][1:]] == ["two"]
