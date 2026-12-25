"""A command line program as chat model, and the backup for it. No program is started."""
import contextlib
import json

import pytest

from src import main
from src.brain.agent_loop import AgentLoop, TurnRecord
from src.core.interfaces import AgentAnswer, ChatModelError, CodingAgent, CodingAgentError, ToolContext, ToolSpec
from src.core.roles import RoleRegistry
from src.llm import fallback
from src.llm.agent_chat_model import AgentChatModel
from src.llm.claude_cli import ClaudeCli
from src.llm.fallback import FallbackChatModel
from src.llm.openai_compatible import OpenAICompatibleChatModel
from src.tools.toolbox import Toolbox
from tests.fakes import FakeToolSource, ScriptedChatModel, says

LOOKUP = ToolSpec("lookup", "finds things", {"type": "object", "properties": {}})


class ScriptedAgent(CodingAgent):
    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked = []

    def following(self, instructions):
        self.instructions = instructions
        return self

    async def ask(self, prompt, answer_schema, conversation=None):
        self.asked.append((self.instructions, json.loads(prompt.splitlines()[1]), conversation))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, AgentAnswer) else AgentAnswer(answer, "c")


def answers(reply="", *actions):
    return {"reply": reply, "actions": [{"name": name, "arguments": arguments} for name, arguments in actions]}


async def test_the_program_chooses_and_the_loop_runs_the_tool():
    agent = ScriptedAgent(answers("", ("lookup", '{"a": 1}')), answers(" done "))
    source = FakeToolSource(lookup="found")
    toolbox = await Toolbox([source]).open(ToolContext("s", RoleRegistry.SUPERVISOR))
    record = TurnRecord()
    loop = AgentLoop(AgentChatModel("haiku", agent.following), context_tokens=4096, max_reply_tokens=512)
    assert await loop.run("be kind", [], "hi", toolbox, 0.0, record) == "done"
    assert source.received == [("lookup", {"a": 1})]
    instructions, conversation, earlier = agent.asked[1]
    assert instructions.startswith("be kind") and '"name": "lookup"' in instructions and earlier is None
    assert [message["role"] for message in conversation] == ["user", "assistant", "tool"]
    assert conversation[2]["content"] == "found"
    assert [step["model"] for step in record.steps if step["kind"] == "model"] == ["haiku", "haiku"]


async def test_a_program_that_tried_to_call_a_tool_itself_is_asked_again():
    agent = ScriptedAgent(AgentAnswer(answers("no such tool"), "c", tried_tools=True), answers("", ("lookup", "{}")))
    reply = await AgentChatModel("haiku", agent.following).complete([{"role": "user", "content": "hi"}], [LOOKUP], 0)
    assert [call.name for call in reply.tool_calls] == ["lookup"] and len(agent.asked) == 2
    # It corrected itself, so there is nothing to ask
    agent = ScriptedAgent(AgentAnswer(answers("", ("lookup", "{}")), "c", tried_tools=True))
    assert (await AgentChatModel("haiku", agent.following).complete([], [LOOKUP], 0)).tool_calls


async def test_a_reply_that_telegram_would_refuse_is_cut():
    reply = await AgentChatModel("haiku", ScriptedAgent(answers("x" * 9000)).following).complete([], [], 0)
    assert len(reply.content) < 4000 and reply.finish_reason == "length"


async def test_the_backup_answers_until_the_pause_is_over(monkeypatch, caplog):
    now = [1000.0]
    monkeypatch.setattr(fallback.time, "monotonic", lambda: now[0])
    agent = ScriptedAgent(CodingAgentError("limit reached", "private text"), answers("back"))
    backup = ScriptedChatModel(says("one"), says("two"))
    model = FallbackChatModel(AgentChatModel("haiku", agent.following), backup, pause_seconds=300)
    messages = [{"role": "user", "content": "hi"}]
    first, second = await model.complete(messages, [LOOKUP], 0), await model.complete(messages, [LOOKUP], 0)
    assert (first.content, second.content) == ("one", "two")
    # Also stored with other conversations, so it may not quote the one that failed
    assert first.instead_of == second.instead_of == "limit reached"
    assert len(agent.asked) == 1 and backup.requests[0] == {"messages": messages, "tools": ["lookup"]}
    assert "backup" in caplog.text and "private text" not in caplog.text
    now[0] += 301
    third = await model.complete(messages, [], 0)
    assert (third.content, third.instead_of) == ("back", "")


async def test_when_both_fail_the_error_of_the_backup_is_reported():
    model = FallbackChatModel(ScriptedChatModel(ChatModelError("first")), ScriptedChatModel(ChatModelError("second")))
    with pytest.raises(ChatModelError, match="second"):
        await model.complete([], [], 0)


@pytest.mark.parametrize("backup", [says("ok"), ChatModelError("not running")])
async def test_the_reason_is_stored_with_the_step(backup):
    model = FallbackChatModel(ScriptedChatModel(ChatModelError("limit reached")), ScriptedChatModel(backup))
    toolbox = await Toolbox([]).open(ToolContext("s", RoleRegistry.SUPERVISOR))
    record = TurnRecord()
    with contextlib.suppress(ChatModelError):
        await AgentLoop(model, context_tokens=4096, max_reply_tokens=512).run("s", [], "hi", toolbox, 0.0, record)
    assert record.steps[0]["instead_of"] == "limit reached"


async def test_the_program_is_started_with_the_settings_for_conversations(tmp_path, monkeypatch, caplog):
    started = []

    async def run(agent, command, prompt):
        started.append((agent, command))
        raise CodingAgentError("stopped here")

    for name, value in {"CHAT_AGENT": "claude", "CHAT_AGENT_MODEL": "small", "CHAT_AGENT_TIMEOUT_SECONDS": 7.0,
                        "CLAUDE_CODE_OAUTH_TOKEN": "t", "ANTHROPIC_API_KEY": None}.items():
        monkeypatch.setattr(main.settings, name, value)
    monkeypatch.setattr(ClaudeCli, "_run", run)
    monkeypatch.setattr(OpenAICompatibleChatModel, "complete", ScriptedChatModel(says("local")).complete)
    reply = await main._chat_model(tmp_path).complete([{"role": "system", "content": "be kind"}], [LOOKUP], 0)
    assert (reply.content, reply.instead_of) == ("local", "stopped here")
    agent, command = started[0]
    assert command[command.index("--model") + 1] == "small" and "--no-session-persistence" in command
    assert command[command.index("--tools") + 1] == ""
    assert agent._timeout_seconds == 7.0 and agent._environment["CLAUDE_CODE_OAUTH_TOKEN"] == "t"
    assert "no sign-in" not in caplog.text
    monkeypatch.setattr(main.settings, "CLAUDE_CODE_OAUTH_TOKEN", None)
    main._chat_model(tmp_path)
    assert "no sign-in" in caplog.text


def test_the_setting_decides_who_answers(tmp_path, monkeypatch):
    monkeypatch.setattr(main.settings, "CHAT_AGENT", "")
    assert isinstance(main._chat_model(tmp_path), OpenAICompatibleChatModel)
    monkeypatch.setattr(main.settings, "CHAT_AGENT", "claude")
    assert isinstance(main._chat_model(tmp_path), FallbackChatModel)
    monkeypatch.setattr(main.settings, "CHAT_AGENT", "other")
    with pytest.raises(ValueError, match="Supported: claude"):
        main._chat_model(tmp_path)


def test_conversations_are_not_stored_a_second_time(tmp_path):
    assert "--no-session-persistence" in ClaudeCli("m", "", tmp_path, {}, keeps_conversations=False)._command({}, None)
    assert "--no-session-persistence" not in ClaudeCli("m", "", tmp_path, {})._command({}, None)
