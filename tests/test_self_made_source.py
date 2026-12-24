"""Self-made tools as the assistant sees them, and the answers the user gives through Telegram and the API."""
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src import main
from src.core.interfaces import InvalidToolArguments, ToolContext
from src.core.roles import RoleRegistry
from src.evolution.sandbox import Sandbox, ToolRun
from src.evolution.store import ToolStore
from src.perception import rest_api
from src.perception.telegram_bot import TelegramBot
from src.tools.self_made_source import SelfMadeToolError, SelfMadeToolSource
from src.tools.toolbox import Toolbox
from src.utils.credentials import CredentialError
from tests.fakes import FakeToolSource

CONTEXT = ToolContext("telegram_1", RoleRegistry.SUPERVISOR)
TOOL = {
    "name": "double", "description": "把數字加倍。", "returns": "兩倍", "requirements": ["回傳兩倍"], "source": "SOURCE",
    "parameters": {
        "type": "object", "properties": {"n": {"type": "integer", "description": "數字"}}, "required": ["n"], "additionalProperties": False,
    },
}


class FakeWorkshop:
    def __init__(self):
        self.started, self.answers, self.reply, self.listening = [], [], "已啟用", False

    def start(self, request, context):
        self.started.append((request, context))

    async def ask_version(self, name, context):
        raise LookupError(name)

    async def answer(self, code, option, session_id, notify):
        if isinstance(self.reply, Exception):
            raise self.reply
        self.answers.append((code, option, session_id))
        if notify:
            await notify(json.dumps({"__type": "inline_keyboard", "text": "?", "options": ["好"], "code": "c" * 22}))
        return self.reply

    async def answer_in_words(self, code, text, session_id, notify):
        self.answers.append((code, text, session_id))
        return "收到"

    async def hear(self, text, session_id, notify):
        if isinstance(self.reply, Exception):
            raise self.reply
        return await self.answer_in_words("waiting", text, session_id, notify) if self.listening else None

    def pending_questions(self):
        return {"code": {"text": "?"}}


class FakeSandbox(Sandbox):
    def __init__(self):
        self.received = []
        self.run_result = ToolRun(result=6)

    async def run(self, source, arguments, trace=False):
        self.received.append((source, arguments))
        return self.run_result


@pytest.fixture
def store(tmp_path):
    return ToolStore(tmp_path)


@pytest.fixture
def source(store):
    return SelfMadeToolSource(store, FakeSandbox(), FakeWorkshop())


async def test_an_enabled_tool_is_usable_in_the_next_turn(store, source):
    toolbox = Toolbox([source])
    assert {spec.name for spec in (await toolbox.open(CONTEXT)).specs} == {"make_tool", "choose_tool_version"}
    store.enable("double", store.add_version(TOOL))
    tools = await toolbox.open(CONTEXT)
    assert "兩倍" in next(spec.description for spec in tools.specs if spec.name == "double")
    outcome = await tools.call("double", {"n": 3})
    assert outcome.succeeded and json.loads(outcome.text) == {"result": 6}
    assert source._sandbox.received == [("SOURCE", {"n": 3})]


async def test_a_failure_in_the_sandbox_is_a_failure_of_the_tool(store, source):
    store.enable("double", store.add_version(TOOL))
    await source.list_specs(CONTEXT)
    source._sandbox.run_result = ToolRun(error="ValueError: x")
    with pytest.raises(SelfMadeToolError, match="ValueError: x"):
        await source.call("double", {"n": 3}, CONTEXT)


@pytest.mark.parametrize("arguments", [{"n": "3"}, {"n": 3, "m": 1}, {}])
async def test_arguments_the_program_was_not_tested_with_are_returned_to_the_model(store, source, arguments):
    store.enable("double", store.add_version(TOOL))
    await source.list_specs(CONTEXT)
    with pytest.raises(InvalidToolArguments):
        await source.call("double", arguments, CONTEXT)
    assert source._sandbox.received == []


async def test_a_damaged_index_costs_only_the_self_made_tools(source, tmp_path):
    (tmp_path / "index.json").write_text("{bad", "utf-8")
    opened = await Toolbox([FakeToolSource("mcp", web_search="x"), source]).open(CONTEXT)
    assert [spec.name for spec in opened.specs] == ["web_search", "make_tool", "choose_tool_version"] and opened.unavailable == []


async def test_without_a_chat_the_model_does_not_promise_a_message(source):
    async def notify(text):
        pass
    silent = await source.call("make_tool", {"request": "加倍"}, CONTEXT)
    told = await source.call("make_tool", {"request": "加倍"}, ToolContext("telegram_1", RoleRegistry.SUPERVISOR, notify))
    assert "GET /self-made-tools" in silent and "直接傳給你" not in silent
    assert "直接傳給你" in told


async def test_a_self_made_tool_cannot_replace_another_one(store, source):
    store.enable("double", store.add_version(TOOL))
    original = FakeToolSource("mcp", double="original")
    tools = await Toolbox([original, source]).open(CONTEXT)
    assert (await tools.call("double", {"n": 3})).text == "original"


async def test_the_request_is_passed_on_and_the_model_is_told_that_nothing_is_ready(source):
    assert "還沒有做好" in await source.call("make_tool", {"request": "加倍"}, CONTEXT)
    assert source._workshop.started == [("加倍", CONTEXT)]
    with pytest.raises(InvalidToolArguments):
        await source.call("make_tool", {"request": " "}, CONTEXT)


async def test_the_model_has_no_way_to_approve(source):
    specs = await source.list_specs(CONTEXT)
    fields = {name for spec in specs for name in spec.parameters["properties"]}
    assert fields == {"request", "name"}


class TestTelegram:
    @pytest.fixture
    def sent(self):
        return []

    @pytest.fixture
    def context(self, sent):
        async def send_message(**message):
            sent.append(message)

        return SimpleNamespace(bot=SimpleNamespace(send_message=send_message))

    async def press(self, bot, context, data):
        async def nothing(*_, **__):
            pass

        query = SimpleNamespace(data=data, answer=nothing, edit_message_text=nothing, message=None)
        await bot.handle_callback_query(SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=1)), context)

    async def test_a_button_goes_to_the_program_and_not_to_the_model(self, context, sent):
        class NoModel:
            async def process(self, *_, **__):
                raise AssertionError("the model was asked")

        workshop = FakeWorkshop()
        bot = TelegramBot(NoModel(), workshop)
        code = "x" * 22
        await bot._send_message_or_buttons(context, 1, json.dumps(
            {"__type": "inline_keyboard", "text": "?", "options": ["核准", "不要做"], "code": code}))
        data = sent[0]["reply_markup"].inline_keyboard[1][0].callback_data
        assert len(data.encode()) <= 64
        await self.press(bot, context, data)
        assert workshop.answers == [(code, 1, "telegram_1")]
        assert sent[1]["reply_markup"] and "已啟用" in sent[2]["text"]

    async def write(self, bot, context, text):
        message = SimpleNamespace(text=text)
        await bot.handle_message(SimpleNamespace(message=message, effective_chat=SimpleNamespace(id=1)), context)

    async def test_an_announced_message_goes_to_the_program_and_any_other_to_the_model(self, context, sent):
        class Model:
            received = []

            async def process(self, event, **_):
                self.received.append(event.content)
                return SimpleNamespace(content="嗨", tool_calls=[])

        workshop = FakeWorkshop()
        bot = TelegramBot(Model(), workshop)
        await self.write(bot, context, "你好")
        assert Model.received == ["你好"] and workshop.answers == [] and sent[-1]["text"] == "嗨"
        workshop.listening = True
        await self.write(bot, context, "改成三倍")
        assert Model.received == ["你好"] and workshop.answers == [("waiting", "改成三倍", "telegram_1")] and sent[-1]["text"] == "收到"
        workshop.reply = KeyError("secret")
        await self.write(bot, context, "再改")
        assert Model.received == ["你好"] and "KeyError" in sent[-1]["text"]

    async def test_it_can_write_to_a_chat_on_its_own(self, context, sent):
        bot = TelegramBot(None)
        bot.app = context
        await bot.notifier("telegram_5")("中斷了")
        assert sent[-1]["chat_id"] == 5 and sent[-1]["text"] == "中斷了"
        assert bot.notifier("me") is None and bot.notifier("telegram_x") is None

    async def test_problems_are_told(self, context, sent):
        workshop = FakeWorkshop()
        workshop.reply = KeyError("secret")
        await self.press(TelegramBot(None, workshop), context, "answer:x:0")
        await self.press(TelegramBot(None, None), context, "answer:x:0")
        assert "KeyError" in sent[0]["text"] and "secret" not in sent[0]["text"]
        assert "沒有開啟" in sent[1]["text"]


class TestApi:
    @pytest.fixture
    def client(self, store):
        rest_api.set_dependencies(None, None, None, None, None, FakeWorkshop(), store)
        return TestClient(rest_api.app, base_url="http://127.0.0.1")

    def test_questions_can_be_read_and_answered(self, client):
        assert client.get("/self-made-tools").json() == {"tools": {}, "jobs": [], "questions": {"code": {"text": "?"}}}
        answer = client.post("/self-made-tools/answers", json={"code": "code", "option": 1})
        assert answer.json() == {"message": "已啟用"}
        assert rest_api.app.state.workshop.answers == [("code", 1, None)]

    def test_a_question_can_be_answered_in_words(self, client):
        answer = client.post("/self-made-tools/answers", json={"code": "code", "text": "改成三倍"})
        assert answer.json() == {"message": "收到"}
        assert rest_api.app.state.workshop.answers == [("code", "改成三倍", None)]

    @pytest.mark.parametrize("answer", [{}, {"option": 1, "text": "x"}, {"text": ""}])
    def test_an_answer_is_either_an_option_or_words(self, client, answer):
        assert client.post("/self-made-tools/answers", json={"code": "code", **answer}).status_code == 422
        assert rest_api.app.state.workshop.answers == []

    def test_another_site_cannot_approve(self, client):
        answer = client.post(
            "/self-made-tools/answers", json={"code": "code", "option": 1}, headers={"Origin": "http://evil.example"})
        assert answer.status_code == 403 and rest_api.app.state.workshop.answers == []

    def test_it_says_when_the_feature_is_off(self, client):
        rest_api.set_dependencies(None, None, None, None, None)
        assert client.get("/self-made-tools").status_code == 503


class TestCodingAgentSetting:
    @pytest.fixture
    def chosen(self, monkeypatch):
        def choose(**values):
            for name, value in {"CLAUDE_CODE_OAUTH_TOKEN": None, "ANTHROPIC_API_KEY": None, **values}.items():
                monkeypatch.setattr(main.settings, name, value)
        return choose

    def test_an_unknown_agent_stops_the_start(self, chosen, tmp_path):
        chosen(CODING_AGENT="")
        with pytest.raises(ValueError, match="Supported: claude"):
            main._coding_agent(tmp_path)

    @pytest.mark.parametrize("given, passed_on", [
        ({}, set()),
        ({"ANTHROPIC_API_KEY": "k"}, {"ANTHROPIC_API_KEY", "CLAUDE_CONFIG_DIR"}),
        ({"ANTHROPIC_API_KEY": "k", "CLAUDE_CODE_OAUTH_TOKEN": "t"}, {"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR"}),
    ])
    def test_claude_gets_one_credential(self, chosen, tmp_path, monkeypatch, given, passed_on):
        for name in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CONFIG_DIR"):
            monkeypatch.delenv(name, raising=False)
        chosen(CODING_AGENT="claude", **given)
        environment = main._coding_agent(tmp_path)._environment
        assert {name for name in environment if name.startswith(("CLAUDE", "ANTHROPIC"))} == passed_on


@pytest.mark.parametrize("request_text, started", [
    ("利用 GitHub Token 的工具：讀取 GitHub 上的資料", False),
    ("用 github 憑證列出儲存庫", False),
    ("用 GitLab 的 token 讀取專案", True),
    ("計算文字裡 github 出現幾次", True),
    ("整理 GitHub API 回傳的 JSON", True),
])
async def test_no_tool_is_made_for_what_a_stored_credential_already_does(tmp_path, request_text, started):
    workshop = FakeWorkshop()
    source = SelfMadeToolSource(ToolStore(tmp_path), FakeSandbox(), workshop, lambda: {"github": None})
    toolbox = await Toolbox([source]).open(CONTEXT)
    outcome = await toolbox.call("make_tool", {"request": request_text})
    assert outcome.succeeded == started == bool(workshop.started)
    assert started or "不需要另外做工具" in outcome.text


async def test_unreadable_credentials_do_not_stop_tool_making(tmp_path):
    def unreadable():
        raise CredentialError("damaged")

    workshop = FakeWorkshop()
    source = SelfMadeToolSource(ToolStore(tmp_path), FakeSandbox(), workshop, unreadable)
    await source.call("make_tool", {"request": "用 github token"}, CONTEXT)
    assert workshop.started
