import asyncio
import json

from src.brain.agent_loop import AgentLoop
from src.brain.orchestrator import TaskOrchestrator
from src.brain.router import IntentClassifier
from src.core.events import AgentEvent, InputSource
from src.core.interfaces import ChatModel, ChatModelError
from src.memory.conversations import ConversationStore
from src.memory.long_term import LongTermMemory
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


async def test_passwords_never_reach_the_disk(tmp_path):
    model = ScriptedChatModel(calls("secret_manager_store", {"password": "hunter2"}), says("存好了"))
    await send(build(tmp_path, model, FakeToolSource(secret_manager_store="ok")), "記住密碼 hunter2")
    written = "".join(path.read_text("utf-8") for path in tmp_path.rglob("*") if path.is_file())
    assert "已遮蔽" in written and "hunter2" not in written


async def test_a_password_the_model_repeats_is_masked_in_the_reply(tmp_path):
    model = ScriptedChatModel(calls("secret_manager_store", {"password": "hunter2"}), says("密碼是 hunter2"))
    response = await send(build(tmp_path, model, FakeToolSource(secret_manager_store="ok")), "記住密碼 hunter2")
    assert response.content == "密碼是 [已遮蔽]"


async def test_the_answer_of_a_failing_server_is_not_logged(tmp_path, caplog):
    await send(build(tmp_path, ScriptedChatModel(ChatModelError("HTTP 400: hunter2"))), "嗨")
    assert "failed" in caplog.text and "hunter2" not in caplog.text


async def test_a_failed_turn_is_reported_and_not_stored(tmp_path):
    response = await send(build(tmp_path, ScriptedChatModel(ChatModelError("無法連線到模型服務"))), "嗨")
    assert "無法連線到模型服務" in response.content
    assert not (tmp_path / "conversations").exists()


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
