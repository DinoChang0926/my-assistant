"""The programs are real processes, but none of them is Claude, so no sign-in and no network is needed."""
import asyncio
import json
import sys
import time

import pytest

from src.core.interfaces import AgentAnswer, CodingAgentError
from src.llm.claude_cli import ClaudeCli
from src.llm.cli_agent import CliAgent

SCHEMA = {"type": "object", "properties": {"source": {"type": "string"}}, "required": ["source"]}


class OtherCli(CliAgent):
    """A program with other options and another output than Claude: the conversation in the first line, then the answer."""
    label = "Other"
    script = ""

    def _command(self, answer_schema, conversation):
        return [sys.executable, "-c", self.script, conversation or "new"]

    def _read(self, output, exit_code):
        conversation, content = output.splitlines()
        return AgentAnswer(json.loads(content), conversation)


def other(tmp_path, script, credentials=None, **options):
    agent = OtherCli(tmp_path / "empty", credentials or {}, **options)
    agent.script = "import json, os, sys, time\nsys.stdin.reconfigure(encoding='utf-8')\n" + script
    return agent


async def test_another_program_needs_only_its_command_and_its_output(tmp_path):
    agent = other(tmp_path, "print(sys.argv[1] + '+')\nprint(json.dumps({'source': sys.stdin.read()}))")
    first = await agent.ask("算字數", SCHEMA)
    second = await agent.ask("再加一條", SCHEMA, first.conversation)
    assert first == AgentAnswer({"source": "算字數"}, "new+")
    assert second == AgentAnswer({"source": "再加一條"}, "new++")


async def test_the_program_sees_its_credentials_and_no_other_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not chosen")
    agent = other(tmp_path, "print('c')\nprint(json.dumps({'source': ' '.join(os.environ)}))", {"AGENT_KEY": "key"})
    seen = (await agent.ask("", SCHEMA)).content["source"].split()
    assert "AGENT_KEY" in seen
    assert not {"TELEGRAM_BOT_TOKEN", "ANTHROPIC_API_KEY"} & set(seen)


async def test_the_program_starts_in_the_given_folder(tmp_path):
    agent = other(tmp_path, "print('c')\nprint(json.dumps({'source': os.path.basename(os.getcwd()) + str(os.listdir())}))")
    assert (await agent.ask("", SCHEMA)).content["source"] == "empty[]"


@pytest.mark.parametrize("script, expected", [
    ("print('c')\nprint('{}')", "不符合要求的格式"),
    ("print('no answer')", "回應格式不符"),
    ("sys.stderr.write('out of memory')\nsys.exit(3)", "離場碼 3）：out of memory"),
])
async def test_an_unusable_answer_is_an_error_with_its_reason(tmp_path, script, expected):
    with pytest.raises(CodingAgentError, match=expected):
        await other(tmp_path, script).ask("", SCHEMA)


async def test_a_missing_program_is_reported(tmp_path):
    with pytest.raises(CodingAgentError, match="無法啟動 Claude"):
        await ClaudeCli("sonnet", "", tmp_path, {}, program="no-such-program").ask("", SCHEMA)


@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_program_that_never_answers_is_ended(tmp_path, cancelled):
    mark = tmp_path / "mark"
    script = f"open({str(mark)!r}, 'w').close()\ntime.sleep(3)\nos.remove({str(mark)!r})"
    task = asyncio.create_task(other(tmp_path, script, timeout_seconds=60 if cancelled else 1).ask("", SCHEMA))
    started = time.monotonic()
    while not mark.exists():
        assert time.monotonic() - started < 10
        await asyncio.sleep(0.02)
    if cancelled:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancelled else CodingAgentError):
        await task
    await asyncio.sleep(3.2)
    assert mark.exists()


# --- Claude ---------------------------------------------------------------

def claude():
    return ClaudeCli("sonnet", "寫程式", None, {})


def printed(**fields):
    return json.dumps({"is_error": False, "subtype": "success", "session_id": "s1", "result": "", **fields})


def test_claude_gets_no_tools_and_no_settings():
    command = claude()._command(SCHEMA, None)
    assert command[command.index("--tools") + 1] == ""
    assert {"--safe-mode", "--strict-mcp-config", "--disable-slash-commands"} <= set(command)
    assert json.loads(command[command.index("--json-schema") + 1]) == SCHEMA
    assert "--resume" not in command


def test_claude_continues_a_conversation():
    assert claude()._command(SCHEMA, "s1")[-2:] == ["--resume", "s1"]


def test_the_answer_of_claude_is_read():
    assert claude()._read(printed(structured_output={"source": "x"}, num_turns=2), 0) == AgentAnswer({"source": "x"}, "s1")
    assert claude()._read(printed(structured_output={"source": "x"}, num_turns=3), 0).tried_tools


@pytest.mark.parametrize("fields, exit_code", [
    # A failed sign-in, as Claude Code 2.1.355 reports it
    ({"is_error": True, "result": "Failed to authenticate"}, 1),
    ({"is_error": True, "result": "Failed to authenticate", "structured_output": {"source": "x"}}, 0),
    ({"result": "Failed to authenticate", "structured_output": {"source": "x"}}, 1),
    ({"result": "Failed to authenticate"}, 0),
])
def test_a_failure_of_claude_is_not_an_answer(fields, exit_code):
    with pytest.raises(CodingAgentError, match="Failed to authenticate") as raised:
        claude()._read(printed(**fields), exit_code)
    assert "Failed" not in raised.value.reason


def test_the_status_of_a_failure_is_part_of_the_reason():
    with pytest.raises(CodingAgentError) as raised:
        claude()._read(printed(is_error=True, api_error_status=429, result="private"), 1)
    assert raised.value.reason == "Claude 沒有完成（狀態碼 429）"
