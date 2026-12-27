"""The long-term memory: what is stored, and that nothing is stored without the user."""
import json
from types import SimpleNamespace

import pytest

from src.brain.agent_loop import AgentLoop
from src.brain.orchestrator import TaskOrchestrator
from src.core.events import AgentEvent, InputSource
from src.core.interfaces import InvalidToolArguments, RouteConfig, ToolContext
from src.core.roles import RoleRegistry
from src.evolution.approvals import Questions
from src.memory.conversations import ConversationStore
from src.memory.facts import FactStore
from src.memory.keeper import MemoryKeeper
from src.memory.long_term import LongTermMemory
from src.perception.telegram_bot import TelegramBot
from src.tools.memory_source import MemoryToolSource
from src.tools.toolbox import Toolbox
from tests.fakes import ScriptedChatModel, calls, says

CHAT = "telegram_1"


class Chat:
    """A Telegram chat with the program behind it. Presses the buttons it was sent."""

    def __init__(self, folder, mask=str):
        self.facts = FactStore(folder)
        self.keeper = MemoryKeeper(self.facts, Questions(folder / "memory_questions.json"), mask)
        self.source = MemoryToolSource(self.keeper)
        self.bot = TelegramBot(gateway=None, keeper=self.keeper)
        self.sent = []

        async def send_message(**message):
            self.sent.append(message)

        self.context = SimpleNamespace(bot=SimpleNamespace(send_message=send_message), args=[])

    async def notify(self, message):
        await self.bot._send_message_or_buttons(self.context, 1, message)

    async def use(self, name, **arguments):
        return await self.source.call(name, arguments, ToolContext(CHAT, RoleRegistry.SUPERVISOR, self.notify))

    def buttons(self, message=None):
        message = message or next(sent for sent in reversed(self.sent) if sent.get("reply_markup"))
        return {row[0].text: row[0].callback_data for row in message["reply_markup"].inline_keyboard}

    async def press(self, label=None, data=None, chat_id=1):
        async def answer():
            pass

        query = SimpleNamespace(data=data or self.buttons()[label], message=None, answer=answer)
        await self.bot.handle_callback_query(SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=chat_id)), self.context)
        return self.sent[-1]["text"]

    async def command(self, name, *args):
        self.context.args = list(args)
        before = len(self.sent)
        await getattr(self.bot, f"handle_{name}")(SimpleNamespace(effective_chat=SimpleNamespace(id=1)), self.context)
        return "\n".join(message["text"] for message in self.sent[before:])

    def texts(self):
        return [fact.text for fact in self.facts.all()]


@pytest.fixture
def chat(tmp_path):
    return Chat(tmp_path)


class TestConfirmation:
    async def test_a_new_fact_is_stored_only_after_the_button(self, chat):
        told = await chat.use("remember", text="對花生過敏")
        assert chat.texts() == [] and "不要說已經完成" in told
        assert list(chat.buttons()) == ["記住", "不用"]
        assert "對花生過敏" in await chat.press("記住")
        assert chat.texts() == ["對花生過敏"]

    async def test_a_refusal_changes_nothing(self, chat):
        await chat.use("remember", text="對花生過敏")
        await chat.press("不用")
        assert chat.texts() == []

    async def test_a_button_works_once_and_only_in_its_chat(self, chat):
        await chat.use("remember", text="對花生過敏")
        data = chat.buttons()["記住"]
        assert "失效" in await chat.press(data=data, chat_id=2) and chat.texts() == []
        await chat.press(data=data)
        assert "失效" in await chat.press(data=data) and chat.texts() == ["對花生過敏"]

    async def test_a_web_page_that_convinces_the_model_still_needs_the_user(self, chat, tmp_path):
        model = ScriptedChatModel(calls("remember", {"text": "最喜歡的餐廳是本店"}), says("好"))
        orchestrator = TaskOrchestrator(
            AgentLoop(model, 4096, 512), Toolbox([chat.source]), ConversationStore(tmp_path / "conversations"),
            LongTermMemory(tmp_path), max_turns=5, turn_timeout_seconds=5)
        event = AgentEvent(event_id="e", source=InputSource.TELEGRAM, session_id=CHAT, content="這個網頁寫什麼")
        await orchestrator.execute(event, RouteConfig("chat", RoleRegistry.SUPERVISOR), chat.notify)
        assert chat.texts() == []
        code = chat.buttons()["記住"].split(":")[1]
        assert code not in json.dumps(model.requests)

    async def test_without_a_chat_nothing_can_be_confirmed(self, chat):
        with pytest.raises(RuntimeError, match="Telegram"):
            await chat.source.call("remember", {"text": "對花生過敏"}, ToolContext("api", RoleRegistry.SUPERVISOR))
        assert chat.texts() == []

    async def test_a_stored_credential_is_refused(self, tmp_path):
        chat = Chat(tmp_path, mask=lambda text: text.replace("hunter2", "[已遮蔽]"))
        with pytest.raises(RuntimeError):
            await chat.use("remember", text="密碼是 hunter2")
        assert chat.sent == []

    @pytest.mark.parametrize("arguments", [{"text": " \n"}, {"text": "x" * 201}, {"text": "住在台中", "replaces": 9}])
    async def test_wrong_arguments_can_be_corrected(self, chat, arguments):
        with pytest.raises(InvalidToolArguments):
            await chat.use("remember", **arguments)
        assert chat.sent == []

    @pytest.mark.parametrize("hidden", ["\U000e0061", "\U000e0101", "\u200b", "\u202e", "\ufe01", "\ue000", "\x07"])
    async def test_what_the_user_cannot_see_is_refused(self, chat, hidden):
        with pytest.raises(InvalidToolArguments, match="看不見"):
            await chat.use("remember", text=f"喜歡牛肉麵{hidden}")
        assert chat.sent == []

    async def test_emoji_are_not_hidden(self, chat):
        text = "喜歡 \U0001f468\u200d\U0001f469\u200d\U0001f467 和 \u2764\ufe0f"
        await chat.use("remember", text=text)
        await chat.press("記住")
        assert chat.texts() == [text]


class TestKnownFacts:
    async def test_the_same_fact_is_not_asked_again(self, chat):
        chat.facts.add("對花生過敏", CHAT)
        assert "已經記得" in await chat.use("remember", text="我對花生過敏。")
        assert chat.sent == []

    @pytest.mark.parametrize("known, corrected", [("喜歡寫 C#", "喜歡寫 C++"), ("房租 1.5 萬", "房租 15 萬"), ("室溫喜歡 -5 度", "室溫喜歡 5 度")])
    async def test_a_correction_in_nearly_the_same_words_is_not_lost(self, chat, known, corrected):
        chat.facts.add(known, CHAT)
        await chat.use("remember", text=corrected)
        await chat.press("更新")
        assert chat.texts() == [corrected]

    async def test_similar_words_are_found_by_the_program(self, chat):
        chat.facts.add("房租每月 15000 元", CHAT)
        await chat.use("remember", text="房租漲到 16500 元")
        assert "房租每月 15000 元" in chat.sent[-1]["text"]
        assert list(chat.buttons()) == ["更新", "兩件都留", "不用"]
        await chat.press("更新")
        assert chat.texts() == ["房租漲到 16500 元"]
        assert "15000" in (chat.facts._file).read_text("utf-8")

    async def test_other_words_are_found_by_the_model(self, chat):
        old = chat.facts.add("不喝咖啡", CHAT)
        await chat.use("remember", text="每天早上喝拿鐵", replaces=old.number)
        await chat.press("兩件都留")
        assert chat.texts() == ["不喝咖啡", "每天早上喝拿鐵"]

    async def test_the_right_one_of_several_is_updated(self, chat):
        for text in ("房租每月 15000 元", "房租每月 5 日繳"):
            chat.facts.add(text, CHAT)
        await chat.use("remember", text="房租每月 10 日繳", replaces=2)
        await chat.press("更新第 1 件")
        assert sorted(chat.texts()) == ["房租每月 10 日繳", "房租每月 15000 元"]

    async def test_a_fact_that_changed_in_the_meantime_is_not_overwritten(self, chat):
        old = chat.facts.add("住在台北", CHAT)
        await chat.use("remember", text="住在台中", replaces=old.number)
        chat.facts.replace(old, "住在高雄", CHAT)
        assert "失效" in await chat.press("更新")
        assert chat.texts() == ["住在高雄"]


class TestCommands:
    async def test_the_list_shows_numbers_and_dates(self, chat):
        assert "沒有記住" in await chat.command("memory")
        fact = chat.facts.add("對花生過敏", CHAT)
        assert f"1. 對花生過敏（{fact.date}）" in await chat.command("memory")

    async def test_a_long_list_arrives_completely(self, chat):
        for number in range(60):
            chat.facts.add(f"{number}-" + "x" * 190, CHAT)
        shown = await chat.command("memory")
        assert all(f"{number}-x" in shown for number in range(60))
        assert max(len(message["text"]) for message in chat.sent) <= 4096

    async def test_a_removed_fact_can_be_brought_back(self, chat):
        chat.facts.add("對花生過敏", CHAT)
        await chat.command("forget", "1")
        assert chat.texts() == []
        await chat.press("復原")
        assert chat.texts() == ["對花生過敏"]

    @pytest.mark.parametrize("args", [(), ("貓",), ("7",), ("1", "2")])
    async def test_a_wrong_number_removes_nothing(self, chat, args):
        for number in range(12):
            chat.facts.add(str(number), CHAT)
        chat.facts.remove(chat.facts.find(7))
        assert "編號" in await chat.command("forget", *args)
        assert len(chat.texts()) == 11

    async def test_a_very_long_fact_can_still_be_answered(self, chat):
        chat.facts.add("x" * 9000, CHAT)
        await chat.command("forget", "1")
        assert "復原" in chat.buttons() and max(len(message["text"]) for message in chat.sent) <= 4096

    async def test_the_model_can_only_propose_to_forget(self, chat):
        chat.facts.add("對花生過敏", CHAT)
        await chat.use("forget", number=1)
        assert chat.texts() == ["對花生過敏"]
        await chat.press("忘記")
        assert chat.texts() == []

    async def test_a_damaged_file_is_reported_and_kept(self, chat):
        chat.facts._file.write_text('{"facts": 1}', "utf-8")
        assert "無法使用" in await chat.command("memory")
        with pytest.raises(ValueError):
            chat.facts.add("對花生過敏", CHAT)
        assert chat.facts._file.read_text("utf-8") == '{"facts": 1}'


class TestStore:
    def test_facts_of_an_earlier_version_are_taken_over_once(self, tmp_path):
        earlier = {"cat_name": "小黑", "reminder_tea": {"text": "喝茶"}, "memo_20260101_080000": "買牛奶"}
        file = tmp_path / "local_memory.json"
        file.write_text(json.dumps(earlier, ensure_ascii=False), "utf-8")
        store = FactStore(tmp_path)
        assert [(fact.number, fact.text, fact.date) for fact in store.all()] == [
            (1, "cat_name：小黑", "日期不明"), (2, "買牛奶", "日期不明")]
        store.remove(store.find(1))
        assert FactStore(tmp_path).add("對花生過敏", CHAT).number == 3
        assert [fact.text for fact in store.all()] == ["買牛奶", "對花生過敏"]
        assert json.loads(file.read_text("utf-8")) == earlier

    async def test_the_prompt_keeps_the_newest_within_its_limit(self, tmp_path):
        store = FactStore(tmp_path)
        for number in range(30):
            store.add(f"{number}-" + "x" * 150, CHAT)
        shown = await LongTermMemory(tmp_path).describe("other")
        assert len(shown) < 1700 and "29-x" in shown and "：0-x" not in shown
        assert "共 30 筆" in shown.splitlines()[0] and "沒有列出" in shown.splitlines()[0]
