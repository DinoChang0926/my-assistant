import pytest

from src.brain.agent_loop import AgentLoop, TurnRecord
from src.core.interfaces import ChatModelError, ToolContext
from src.core.roles import RoleRegistry
from src.tools.toolbox import Toolbox
from tests.fakes import FakeToolSource, ScriptedChatModel, calls, says

CONTEXT = ToolContext("session", RoleRegistry.SUPERVISOR)


async def run(model, *sources, history=(), max_steps=8, record=None):
    toolbox = await Toolbox(list(sources)).open(CONTEXT)
    loop = AgentLoop(model, context_tokens=4096, max_reply_tokens=512, max_steps=max_steps)
    return await loop.run("system", list(history), "hello", toolbox, 0.0, record or TurnRecord())


async def test_plain_answer_is_returned_with_the_complete_turn():
    record = TurnRecord()
    assert await run(ScriptedChatModel(says("hi")), record=record) == "hi"
    assert record.messages == [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}]


async def test_tool_result_is_given_back_to_the_model():
    source = FakeToolSource(lookup={"answer": 42})
    model = ScriptedChatModel(calls("lookup", {"key": "x"}), says("it is 42"))
    record = TurnRecord()
    await run(model, source, record=record)
    assert source.received == [("lookup", {"key": "x"})]
    assert model.requests[1]["messages"][-1] == {"role": "tool", "tool_call_id": "call_1", "content": '{"answer": 42}'}
    assert record.executed == [{"name": "lookup", "succeeded": True}]


@pytest.mark.parametrize(
    "reply, expected",
    [
        (calls("lookup", raw="{not json"), "JSON"),
        (calls("lookup", raw="[1]"), "JSON 物件"),
        (calls("missing"), "沒有名為 missing"),
        (calls("broken"), "RuntimeError: boom"),
    ],
)
async def test_a_failing_call_is_explained_to_the_model(reply, expected):
    model = ScriptedChatModel(reply, says("sorry"), says("sorry"))
    record = TurnRecord()
    await run(model, FakeToolSource(lookup="ok", broken=RuntimeError("boom")), record=record)
    assert expected in model.requests[1]["messages"][-1]["content"]
    [step] = [step for step in record.steps if step["kind"] == "tool"]
    assert step["succeeded"] is False


async def test_malformed_arguments_are_not_replayed_to_the_server():
    model = ScriptedChatModel(calls("lookup", raw="{not json"), says("sorry"), says("sorry"))
    await run(model, FakeToolSource(lookup="ok"))
    assert model.requests[1]["messages"][-2]["tool_calls"][0]["function"]["arguments"] == "{}"


async def test_empty_reply_is_retried_once_and_the_hint_is_not_stored():
    model = ScriptedChatModel(says(""), says("here"))
    record = TurnRecord()
    assert await run(model, record=record) == "here"
    assert len(model.requests) == 2
    assert [message["role"] for message in record.messages] == ["user", "assistant"]
    assert [step["outcome"] for step in record.steps] == ["empty", "text"]


async def test_two_empty_replies_are_an_error():
    with pytest.raises(ChatModelError):
        await run(ScriptedChatModel(says(""), says("")))


async def test_empty_reply_after_tools_reports_what_was_done():
    result = await run(ScriptedChatModel(calls("send"), says(""), says("")), FakeToolSource(send="ok"))
    assert result == "已執行：send"


async def test_a_failed_tool_is_not_reported_as_done_when_the_model_stays_silent():
    model = ScriptedChatModel(calls("send"), calls("save"), says(""), says(""))
    result = await run(model, FakeToolSource(send=RuntimeError("offline"), save="ok"))
    assert result == "已執行：save；執行失敗：send"


async def test_step_limit_forces_an_answer_without_tools():
    model = ScriptedChatModel(calls("lookup"), calls("lookup"), says("partial"))
    result = await run(model, FakeToolSource(lookup="ok"), max_steps=2)
    assert result == "partial"
    assert model.requests[-1]["tools"] == []


async def test_cut_off_answer_is_marked():
    assert "已截斷" in (await run(ScriptedChatModel(says("long", finish_reason="length"))))


class TestCorrection:
    """A call with wrong arguments is refused before the tool runs, and the model has to correct it."""

    SCHEMA = {
        "type": "object",
        "properties": {"options": {"type": "array", "items": {"type": "string"}}},
        "required": ["options"],
    }
    WRONG = {"options": [{"text": "飯"}]}
    RIGHT = {"options": ["飯"]}

    def source(self, **results):
        return FakeToolSource(schemas={"choose": self.SCHEMA}, choose="ok", **results)

    async def test_the_model_is_told_what_is_wrong_and_the_tool_does_not_run(self):
        source, record = self.source(), TurnRecord()
        model = ScriptedChatModel(calls("choose", self.WRONG), calls("choose", self.RIGHT), says("done"))
        assert await run(model, source, record=record) == "done"
        assert source.received == [("choose", self.RIGHT)]
        told = model.requests[1]["messages"][-1]["content"]
        assert "options[0]" in told and '{"options": ["文字"]}' in told
        assert [step.get("rejected") for step in record.steps if step["kind"] == "tool"] == [True, None]

    async def test_a_model_that_gives_up_is_asked_to_correct_the_call(self):
        source, record = self.source(), TurnRecord()
        model = ScriptedChatModel(
            calls("choose", self.WRONG), says("抱歉，有技術問題"), calls("choose", self.RIGHT), says("done")
        )
        assert await run(model, source, record=record) == "done"
        assert source.received == [("choose", self.RIGHT)]
        assert "options[0]" in model.requests[2]["messages"][-1]["content"]
        assert [step.get("correction") for step in record.steps if step["kind"] == "model"] == [None, None, True, None]
        # Neither the request to correct nor the withdrawn answer become history
        assert "技術問題" not in str(record.messages) and "系統提示" not in str(record.messages)

    async def test_the_model_may_ask_the_user_for_what_is_missing(self):
        model = ScriptedChatModel(calls("choose"), says("缺少資訊"), says("有哪些選項？"))
        assert await run(model, self.source()) == "有哪些選項？"

    async def test_the_user_learns_the_reason_if_the_model_still_gives_up(self):
        model = ScriptedChatModel(calls("choose"), says("有問題"), says("抱歉，有技術問題"))
        assert "choose 沒有執行：參數 缺少 options" in await run(model, self.source())

    async def test_it_stops_after_three_rejected_rounds(self):
        source = self.source()
        model = ScriptedChatModel(*[calls("choose", self.WRONG)] * 3, says("沒有完成"))
        assert "options[0]" in await run(model, source)
        assert source.received == []
        assert model.requests[-1]["tools"] == []

    async def test_empty_replies_after_a_rejected_call_still_give_the_reason(self):
        model = ScriptedChatModel(*[calls("choose")] * 3, says(""), says(""))
        assert await run(model, self.source()) == "沒有完成。\n\n（choose 沒有執行：參數 缺少 options）"

    async def test_a_rejected_call_does_not_count_as_executed(self):
        record = TurnRecord()
        await run(ScriptedChatModel(calls("choose"), says("?"), says("?")), self.source(), record=record)
        assert record.executed == []

    async def test_a_tool_that_ran_and_failed_is_not_repeated(self):
        """It may have done part of its work, for example created an event."""
        source = self.source(create=RuntimeError("timeout"))
        model = ScriptedChatModel(calls("create"), says("行程沒有建立成功"))
        assert await run(model, source) == "行程沒有建立成功"
        assert len(source.received) == 1
