"""The workflow that makes tools, with a prepared agent and programs that are ordinary functions here."""
import asyncio
import copy
import json

import pytest

from src.core.interfaces import AgentAnswer, CodingAgent, CodingAgentError, ToolContext
from src.core.roles import RoleRegistry
from src.evolution.approvals import BY_TEXT, Questions
from src.evolution.checks import problem_of_proposal, same_value
from src.evolution.sandbox import SandboxUnavailable, ToolRun
from src.evolution.store import ToolStore
from src.evolution import workshop as workshop_module
from src.evolution.workshop import VERSIONS, Workshop
from src.tools.toolbox import Toolbox
from tests.fakes import FakeToolSource

CHAT = "telegram_1"
REQUEST = "做一個把數字加倍的工具，3 要得到 6"
PARAMETERS = {
    "type": "object", "properties": {"n": {"type": "integer", "description": "數字"}}, "required": ["n"], "additionalProperties": False,
}
TOOL = {
    "name": "double", "description": "把數字加倍。", "parameters": PARAMETERS, "returns": "整數，兩倍", "requirements": ["回傳兩倍"],
    "plan": ["乘以二"], "examples": [{"arguments": {"n": 3}, "expected": 6}],
}
QUESTION = {"question": "負數也要加倍嗎？", "why": "-1 會得到 -2 或 -1", "options": ["要", "不要"]}


def case(n, expected=None):
    return {"why": f"檢查 {n}", "arguments": {"n": n}, "expected": n * 2 if expected is None else expected}


EXAM = [case(n) for n in (10, 11, 12, 13, 14, 100)]


def broken(n):
    raise ValueError("bad")


def program(name):
    return f"def run(n):\n    return {name}"


PROGRAMS = {
    program("right"): lambda n: n * 2,
    program("wrong"): lambda n: n,
    program("wrong_for_100"): lambda n: 0 if n == 100 else n * 2,
    program("zero_from_12"): lambda n: 0 if n >= 12 else n * 2,
    program("broken_for_100"): lambda n: broken(n) if n == 100 else n * 2,
}


class Agent(CodingAgent):
    """Knows which step it is asked for by the form. The last program is handed out again and again."""

    def __init__(self, *programs, proposals=(), exams=(EXAM,)):
        self.programs = [program(name) for name in programs or ("right",)]
        self.proposals = [{"impossible": "", "questions": [], "tool": TOOL, **changes} for changes in proposals] or [
            {"impossible": "", "questions": [], "tool": TOOL}]
        self.exams = list(exams)
        self.asked = []
        self.problem = None
        self.hangs = False

    async def ask(self, prompt, answer_schema, conversation=None):
        if self.problem:
            raise self.problem
        if self.hangs:
            await asyncio.Event().wait()
        step = next(step for step in ("source", "cases", "questions") if step in answer_schema["properties"])
        conversation = conversation or f"conversation {len({entry['conversation'] for entry in self.asked}) + 1}"
        self.asked.append({"step": step, "prompt": prompt, "conversation": conversation})
        prepared = {"source": self.programs, "cases": self.exams, "questions": self.proposals}[step]
        answer = copy.deepcopy(prepared.pop(0) if len(prepared) > 1 else prepared[0])
        return AgentAnswer(answer if step == "questions" else {step: answer}, conversation)

    def prompts(self, step):
        return [entry["prompt"] for entry in self.asked if entry["step"] == step]


class FakeSandbox:
    def __init__(self):
        self.received = []
        self.available = True

    async def run(self, source, arguments, trace=False):
        if not self.available:
            raise SandboxUnavailable("隔離環境沒有回應")
        self.received.append((source, arguments))
        try:
            return ToolRun(result=PROGRAMS[source](**arguments), trace=["n = 3"] if trace else [])
        except ValueError as error:
            return ToolRun(error=f"ValueError: {error}")


class Chat:
    """The user, seeing messages and pressing buttons."""

    def __init__(self, tmp_path, agent):
        self.messages = []
        self.agent = agent
        self.store = ToolStore(tmp_path)
        self.questions = Questions(tmp_path / "questions.json")
        self.sandbox = FakeSandbox()
        self.workshop = Workshop(agent, self.sandbox, self.store, self.questions, Toolbox([FakeToolSource("mcp", web_search="x")]))

    async def notify(self, message):
        self.messages.append(message)

    async def request(self, request=REQUEST):
        self.workshop.start(request, ToolContext(CHAT, RoleRegistry.SUPERVISOR, self.notify))
        await self.workshop.wait()

    @property
    def buttons(self):
        return json.loads(self.messages[-1])

    async def press(self, label, session_id=CHAT):
        question = self.buttons
        reply = await self.workshop.answer(question["code"], question["options"].index(label), session_id, self.notify)
        await self.workshop.wait()
        return reply

    async def write(self, text, session_id=CHAT):
        reply = await self.workshop.hear(text, session_id, self.notify)
        await self.workshop.wait()
        return reply

    @property
    def job(self):
        return self.store.recent_jobs(1)[0]

    @property
    def enabled(self):
        return [tool["name"] for tool in self.store.enabled_tools()]

    def said(self, text):
        return any(text in message for message in self.messages)


@pytest.fixture
def chat(tmp_path):
    return lambda *programs, **options: Chat(tmp_path, Agent(*programs, **options))


async def test_a_tool_is_in_use_only_after_two_approvals(chat):
    user = chat()
    await user.request()
    assert user.buttons["options"] == ["核准", BY_TEXT, "不要做"]
    assert not user.agent.prompts("source") and not user.sandbox.received
    for shown in ("把數字加倍。", "回傳兩倍", "乘以二", '{"n": 3} → 6'):
        assert user.said(shown)

    await user.press("核准")
    assert user.buttons["options"] == ["啟用", BY_TEXT, "不要"]
    assert user.enabled == []
    # Real results and the program itself
    assert user.said('{"n": 100} → 200') and user.said(program("right"))

    assert "現在就可以用" in await user.press("啟用")
    assert user.enabled == ["double"]
    assert user.job["status"] == "enabled"


@pytest.mark.parametrize("approvals", [0, 1])
async def test_a_refusal_leaves_nothing_in_use(chat, approvals):
    user = chat()
    await user.request()
    for _ in range(approvals):
        await user.press("核准")
    assert "不做了" in await user.press(user.buttons["options"][-1])
    assert user.enabled == [] and user.job["status"] == "declined"


async def test_the_writer_never_learns_the_exam(chat):
    """The exam is a separate conversation, and the conversation that writes is not told what is in it."""
    user = chat("wrong", "right")
    await user.request()
    await user.press("核准")
    writer = {entry["conversation"] for entry in user.agent.asked if entry["step"] != "cases"}
    examiner = {entry["conversation"] for entry in user.agent.asked if entry["step"] == "cases"}
    assert len(writer) == len(examiner) == 1 and writer != examiner
    assert "乘以二" not in user.agent.prompts("cases")[0]
    for prompt in user.agent.prompts("source"):
        assert "檢查" not in prompt and '{"n": 1' not in prompt


async def test_an_example_of_the_user_is_not_asked_twice(chat):
    user = chat(exams=[[case(3, 7), *EXAM]])
    await user.request()
    await user.press("核准")
    assert user.buttons["options"][0] == "啟用"
    assert [item["arguments"]["n"] for item in user.job["results"]] == [3, 10, 11, 12, 13, 14, 100]


async def test_two_answers_at_once_start_one_piece_of_work(chat):
    user = chat()
    codes = []
    for _ in range(2):
        await user.request()
        codes.append(user.buttons["code"])
    user.agent.hangs = True
    replies = await asyncio.gather(*(user.workshop.answer(code, 0, CHAT, user.notify) for code in codes))
    assert sorted("開始寫程式" in reply for reply in replies) == [False, True]
    # The other approval was not used up
    assert len(user.questions.pending()) == 1
    with pytest.raises(RuntimeError):
        user.workshop.start(REQUEST, ToolContext(CHAT, RoleRegistry.SUPERVISOR, user.notify))
    await asyncio.sleep(0.05)
    await user.workshop.stop()
    assert not user.workshop.busy


async def test_normal_messages_are_not_taken_while_it_works(chat):
    user = chat()
    await user.request()
    first = user.buttons
    await user.request()
    second = user.buttons
    await user.workshop.answer(first["code"], first["options"].index(BY_TEXT), CHAT, user.notify)
    user.agent.hangs = True
    await user.workshop.answer(second["code"], 0, CHAT, user.notify)
    assert await user.workshop.hear("今天天氣如何", CHAT, user.notify) is None
    await asyncio.sleep(0.05)
    await user.workshop.stop()
    # Pressing another button ended the announcement for good
    assert await user.workshop.hear("提醒我吃藥", CHAT, user.notify) is None


async def test_an_announced_answer_waits_while_another_tool_is_made(chat):
    user = chat()
    await user.request()
    await user.press(BY_TEXT)
    user.agent.hangs = True
    # Through the API, for example
    user.workshop.start(REQUEST, ToolContext("api", RoleRegistry.SUPERVISOR))
    assert await user.workshop.hear("今天天氣如何", CHAT, user.notify) is None
    await asyncio.sleep(0.05)
    await user.workshop.stop()
    user.agent.hangs = False
    assert "調整" in await user.write("負數改成 0")


async def test_a_damaged_file_does_not_stop_the_conversation(chat, tmp_path):
    user = chat()
    (tmp_path / "questions.json").write_text("{bad", "utf-8")
    assert await user.workshop.hear("你好", CHAT, user.notify) is None
    assert (tmp_path / "questions.json").read_text("utf-8") == "{bad"


@pytest.mark.parametrize("first, second, same", [
    (0.1 + 0.2, 0.3, True), (6, 6.0, True), (True, 1, False), (10**12, 10**12 + 1, False), (10**400, 1.5, False), ([1, {"a": 2}], [1, {"a": 2}], True),
])
def test_results_are_compared_as_json_values(first, second, same):
    assert same_value(first, second) is same


@pytest.mark.parametrize("approved", [False, True])
async def test_a_failure_is_told_even_if_it_cannot_be_saved(chat, approved):
    user = chat()
    if approved:
        await user.request()

    def full(job):
        raise OSError("disk full")
    if approved:
        started = user.workshop.answer(user.buttons["code"], 0, CHAT, user.notify)
        user.agent.problem = CodingAgentError("沒有回應")
        await started
    user.store.save_job = full
    if not approved:
        user.workshop.start(REQUEST, ToolContext(CHAT, RoleRegistry.SUPERVISOR, user.notify))
    await user.workshop.wait()
    assert "沒有做成" in user.messages[-1]


async def test_the_expected_answers_never_reach_the_sandbox(chat):
    user = chat()
    await user.request()
    await user.press("核准")
    assert {tuple(arguments) for _, arguments in user.sandbox.received} == {("n",)}


async def test_a_wrong_program_is_corrected_with_what_really_happened(chat):
    user = chat("wrong", "right")
    await user.request()
    await user.press("核准")
    correction = user.agent.prompts("source")[1]
    assert "應該得到：6" in correction and "實際得到：3" in correction and "n = 3" in correction
    assert user.job["source"] == program("right")


async def test_it_gives_up_with_the_evidence_and_can_be_repeated(chat):
    user = chat("wrong")
    await user.request()
    await user.press("核准")
    assert len(user.agent.prompts("source")) == VERSIONS
    assert user.said("應該得到：6\n程式得到：3") and user.enabled == []
    assert user.buttons["options"] == ["再試一次", BY_TEXT, "不要"]
    user.agent.programs = [program("right")]
    await user.press("再試一次")
    assert user.buttons["options"][0] == "啟用"


class TestQuestions:
    async def test_the_agent_can_ask_before_it_proposes(self, chat):
        user = chat(proposals=[{"questions": [QUESTION, {**QUESTION, "question": "小數呢？"}]}, {}])
        await user.request()
        assert user.said("負數也要加倍嗎？") and user.said("-1 會得到 -2 或 -1")
        await user.press("B")
        assert user.said("小數呢？") and len(user.agent.asked) == 1
        await user.press("A")
        told = user.agent.prompts("questions")[1]
        assert "問：負數也要加倍嗎？\n答：不要" in told and "問：小數呢？\n答：要" in told
        assert user.buttons["options"][0] == "核准"
        await user.press("核准")
        # The examiner needs the decisions, or its answers differ for a reason that is already settled
        assert "負數也要加倍嗎？ 不要" in user.agent.prompts("cases")[0]

    async def test_a_question_can_be_answered_in_words(self, chat):
        user = chat(proposals=[{"questions": [QUESTION]}, {}])
        await user.request()
        assert "下一則訊息" in await user.press(BY_TEXT)
        await user.write("只有大於 -10 的才要")
        assert "答：只有大於 -10 的才要" in user.agent.prompts("questions")[1]


class TestWords:
    async def test_a_message_is_only_taken_after_the_user_announced_it(self, chat):
        user = chat()
        await user.request()
        assert await user.write("核准") is None
        await user.press(BY_TEXT)
        assert await user.write("核准", "telegram_2") is None
        assert await user.write("改成三倍")
        assert await user.write("今天天氣如何") is None

    async def test_words_never_approve(self, chat):
        user = chat()
        await user.request()
        await user.press(BY_TEXT)
        await user.write("核准")
        assert not user.agent.prompts("source")
        assert "核准" in user.agent.prompts("questions")[1]
        assert user.buttons["options"][0] == "核准"
        await user.press("核准")
        await user.press(BY_TEXT)
        await user.write("啟用")
        assert user.enabled == [] and user.buttons["options"][0] == "核准"

    async def test_a_change_makes_the_old_approval_and_results_worthless(self, chat):
        user = chat()
        await user.request()
        old = user.buttons
        await user.press(BY_TEXT)
        await user.write("改成三倍")
        reply = await user.workshop.answer(old["code"], 0, CHAT, user.notify)
        assert "失效" in reply and not user.agent.prompts("source")

    async def test_the_buttons_still_work_while_words_are_expected(self, chat):
        user = chat()
        await user.request()
        await user.press(BY_TEXT)
        approval = user.buttons
        assert approval["options"][0] == "核准"
        await user.press("核准")
        assert user.buttons["options"][0] == "啟用"
        assert await user.write("你好") is None

    async def test_a_question_without_that_option_takes_no_words(self, chat):
        user = chat()
        user.store.enable("double", user.store.add_version({**TOOL, "source": "x"}))
        await user.workshop.ask_version("double", ToolContext(CHAT, RoleRegistry.SUPERVISOR, user.notify))
        assert "失效" in await user.workshop.answer_in_words(user.buttons["code"], "第 1 版", CHAT, user.notify)


class TestDisputes:
    async def test_the_user_sees_both_answers(self, chat):
        user = chat("wrong_for_100")
        await user.request()
        await user.press("核准")
        assert user.buttons["options"] == ["程式對", "出題對", "這題不算", BY_TEXT]
        assert user.said('輸入：{"n": 100}\n程式得到：0\n出題的一方認為：200\n理由：檢查 100')

    async def test_the_program_is_right(self, chat):
        user = chat("wrong_for_100")
        await user.request()
        await user.press("核准")
        await user.press("程式對")
        assert len(user.agent.prompts("source")) == 1
        assert user.buttons["options"][0] == "啟用" and user.said('{"n": 100} → 0（確認過）')

    async def test_the_exam_is_right_so_the_program_is_corrected(self, chat):
        user = chat("wrong_for_100", "right")
        await user.request()
        await user.press("核准")
        await user.press("出題對")
        assert "應該得到：200" in user.agent.prompts("source")[1]
        assert user.job["source"] == program("right") and user.buttons["options"][0] == "啟用"

    async def test_a_test_can_be_left_out(self, chat):
        user = chat("wrong_for_100")
        await user.request()
        await user.press("核准")
        await user.press("這題不算")
        assert user.buttons["options"][0] == "啟用"
        assert [item["arguments"]["n"] for item in user.job["results"]] == [3, 10, 11, 12, 13, 14]

    async def test_a_crash_cannot_be_declared_right(self, chat):
        user = chat("broken_for_100")
        await user.request()
        await user.press("核准")
        assert user.buttons["options"] == ["出題對", "這題不算", BY_TEXT]

    async def test_words_change_the_rules_and_keep_what_was_decided(self, chat):
        exam = [case(10, 0), *EXAM[1:5], case(100, 0)]
        user = chat(exams=[exam])
        await user.request()
        await user.press("核准")
        await user.press("程式對")
        await user.press(BY_TEXT)
        await user.write("超過 50 就回傳 0")
        told = user.agent.prompts("questions")[1]
        assert '針對輸入 {"n": 100}：超過 50 就回傳 0' in told and '輸入 {"n": 10} 的答案： 20' in told
        assert user.buttons["options"][0] == "核准"


class TestAnswersOfTheAgent:
    @pytest.mark.parametrize("changes, problem", [
        ({"name": "Double"}, "小寫"),
        ({"name": "web_search"}, "已經有內建工具"),
        ({"name": "make_tool"}, "已經有內建工具"),
        ({"parameters": {**PARAMETERS, "additionalProperties": True}}, "additionalProperties"),
        ({"parameters": {**PARAMETERS, "properties": {"n": {"type": "integer"}}}}, "description"),
        ({"parameters": {**PARAMETERS, "type": 5}}, "JSON Schema"),
        ({"parameters": {**PARAMETERS, "$ref": "http://127.0.0.1:1/"}}, "$ref"),
        *(({"parameters": {**PARAMETERS, "properties": {"n": {"type": "object", "description": "d", **inner}}}}, keyword) for inner, keyword in (
            ({"properties": {"x": {"pattern": "^(a+)+$"}}}, "pattern"), ({"items": {"$dynamicRef": "file:///x"}}, "$dynamicRef"),
            ({"anyOf": [{"unevaluatedProperties": False}]}, "unevaluatedProperties"), ({"additionalProperties": {"$ref": "#"}}, "$ref"),
            ({"$schema": "http://json-schema.org/draft-07/schema#", "dependencies": {"default": {"$ref": "http://127.0.0.1:1/"}}}, "$schema"),
        )),
        ({"examples": [{"arguments": {"n": "3"}, "expected": 6}]}, "不符合 parameters"),
    ])
    async def test_an_unusable_proposal_is_returned_with_the_reason(self, chat, changes, problem):
        user = chat(proposals=[{"tool": {**TOOL, **changes}}, {}])
        await user.request()
        assert problem in user.agent.prompts("questions")[1]
        assert user.buttons["options"][0] == "核准"

    @pytest.mark.parametrize("exam, problem", [
        ([case(1)] * 6, "只有 1 組"),
        ([case(n, 0) for n in range(6)], "答案都一樣"),
    ])
    async def test_an_exam_that_proves_nothing_is_returned(self, chat, exam, problem):
        user = chat(exams=[exam, EXAM])
        await user.request()
        await user.press("核准")
        assert problem in user.agent.prompts("cases")[1]
        assert user.buttons["options"][0] == "啟用"

    @pytest.mark.parametrize("source", ["def run(", "def run(m):\n    return m", "x = 1"])
    async def test_a_program_that_cannot_be_called_is_returned(self, chat, source):
        user = chat()
        user.agent.programs.insert(0, source)
        await user.request()
        await user.press("核准")
        assert "不能用" in user.agent.prompts("source")[1]
        assert all(sent != source for sent, _ in user.sandbox.received)

    async def test_it_stops_when_the_answers_stay_unusable(self, chat):
        user = chat(proposals=[{"tool": {**TOOL, "name": "X"}}])
        await user.request()
        assert len(user.agent.asked) == 3 and user.said("沒有做成")

    async def test_a_request_that_is_impossible_is_declined(self, chat):
        user = chat(proposals=[{"impossible": "不能連網"}])
        await user.request()
        assert user.said("不能連網") and user.questions.pending() == {}


class TestProblems:
    @pytest.mark.parametrize("problem, shown", [
        (CodingAgentError("額度用完了"), "額度用完了"), (KeyError("secret"), "KeyError"),
    ])
    async def test_the_user_is_told(self, chat, problem, shown):
        user = chat()
        user.agent.problem = problem
        await user.request()
        assert user.said(shown) and not user.said("secret")
        assert user.job["status"] == "failed"

    async def test_after_the_approval_it_can_be_repeated(self, chat):
        user = chat()
        await user.request()
        user.sandbox.available = False
        await user.press("核准")
        assert user.said("隔離環境沒有回應")
        user.sandbox.available = True
        await user.press("再試一次")
        # The exam was fine and is not made again
        assert len(user.agent.prompts("cases")) == 1 and user.buttons["options"][0] == "啟用"

    async def test_shutting_down_is_told(self, chat):
        user = chat()
        user.agent.hangs = True
        user.workshop.start(REQUEST, ToolContext(CHAT, RoleRegistry.SUPERVISOR, user.notify))
        await asyncio.sleep(0.2)
        assert user.job["log"][0]["text"] == REQUEST
        with pytest.raises(RuntimeError, match="正在製作"):
            user.workshop.start(REQUEST, ToolContext(CHAT, RoleRegistry.SUPERVISOR, user.notify))
        await user.workshop.stop()
        assert user.said("中斷") and not user.workshop.busy

    @staticmethod
    async def restarted(user, tmp_path):
        """The process is killed: nothing gets the chance to clean up. Then the program starts again."""
        user.workshop._task.cancel()
        user.workshop._fail = lambda *_: asyncio.sleep(0)
        await user.workshop.wait()
        after = Chat(tmp_path, Agent())
        asked_for = []
        await after.workshop.report_interrupted(lambda session_id: asked_for.append(session_id) or after.notify)
        return after, asked_for

    async def test_nothing_can_be_approved_that_did_not_arrive(self, chat, monkeypatch):
        monkeypatch.setattr(workshop_module, "_SENDING_PAUSE_SECONDS", 0)
        user = chat()
        await user.request()
        arrive, lost = user.notify, [True]

        async def notify(message):
            if lost and "實際結果" in message:
                raise OSError("network")
            await arrive(message)
        user.notify = notify
        await user.press("核准")
        assert user.buttons["options"] == ["再傳一次"] and not user.said("實際結果")
        lost.clear()
        await user.press("再傳一次")
        assert user.said("實際結果") and user.buttons["options"][0] == "啟用"
        await user.press("啟用")
        assert user.enabled == ["double"]

    async def test_a_short_problem_of_the_network_is_not_noticed(self, chat, monkeypatch):
        monkeypatch.setattr(workshop_module, "_SENDING_PAUSE_SECONDS", 0)
        user = chat()
        arrive, failures = user.notify, [1, 1]

        async def notify(message):
            if failures:
                failures.pop()
                raise OSError("network")
            await arrive(message)
        user.notify = notify
        await user.request()
        assert user.buttons["options"][0] == "核准" and len(user.messages) == 2

    async def test_a_program_with_changing_results_does_not_go_on_forever(self, chat):
        user = chat()
        await user.request()
        run, calls = user.sandbox.run, []

        async def changing(source, arguments, trace=False):
            calls.append(arguments)
            outcome = await run(source, arguments, trace)
            wrong = arguments == {"n": 3} and calls.count({"n": 3}) % 2 == 0
            return ToolRun(result=0) if wrong else outcome
        user.sandbox.run = changing
        await asyncio.wait_for(user.press("核准"), 10)
        assert len(user.agent.prompts("source")) == VERSIONS
        assert user.buttons["options"][0] == "再試一次"

    async def test_strange_files_do_not_stop_the_start(self, chat, tmp_path):
        user = chat()
        user.store.save_job({"id": "20260101-1"})
        (tmp_path / "questions.json").write_text('{"c": {}}', "utf-8")
        await user.workshop.report_interrupted(lambda session_id: user.notify)
        (tmp_path / "questions.json").write_text("[1]", "utf-8")
        await user.workshop.report_interrupted(lambda session_id: user.notify)
        assert user.messages == []

    async def test_after_a_crash_an_approved_tool_can_be_repeated(self, chat, tmp_path):
        user = chat()
        await user.request()
        user.agent.hangs = True
        await user.workshop.answer(user.buttons["code"], 0, CHAT, user.notify)
        await asyncio.sleep(0.2)
        after, asked_for = await self.restarted(user, tmp_path)
        assert asked_for == [CHAT] and after.said("突然中斷")
        assert after.buttons["options"][0] == "再試一次"
        await after.press("再試一次")
        assert after.buttons["options"][0] == "啟用"

    async def test_after_a_crash_before_the_approval_the_user_is_told(self, chat, tmp_path):
        user = chat()
        user.agent.hangs = True
        user.workshop.start(REQUEST, ToolContext(CHAT, RoleRegistry.SUPERVISOR, user.notify))
        await asyncio.sleep(0.2)
        after, _ = await self.restarted(user, tmp_path)
        assert after.said("突然中斷") and after.job["status"] == "failed" and not after.questions.pending()

    async def test_a_normal_restart_repeats_nothing(self, chat):
        user = chat()
        await user.request()
        waiting = user.buttons["code"]
        await user.request()
        await user.press("不要做")
        told = len(user.messages)
        await user.workshop.report_interrupted(lambda session_id: user.notify)
        assert len(user.messages) == told and list(user.questions.pending()) == [waiting]

    async def test_running_work_is_not_taken_for_interrupted(self, chat):
        user = chat()
        user.agent.hangs = True
        user.workshop.start(REQUEST, ToolContext(CHAT, RoleRegistry.SUPERVISOR, user.notify))
        await asyncio.sleep(0.2)
        await user.workshop.report_interrupted(lambda session_id: user.notify)
        assert user.messages == [] and user.job["status"] == "preparing"
        await user.workshop.stop()

    async def test_somebody_else_cannot_answer(self, chat):
        user = chat()
        await user.request()
        assert "失效" in await user.press("核准", "telegram_2")
        assert not user.agent.prompts("source")

    async def test_an_approval_counts_only_for_what_was_shown(self, chat):
        user = chat()
        await user.request()
        job = user.job
        job["tool"]["requirements"] = ["回傳三倍"]
        user.store.save_job(job)
        assert "失效" in await user.press("核准")

    @pytest.mark.parametrize("field, value", [("earlier", [{"arguments": {"n": 4}, "expected": 9}]), ("unusable", 1), ("replaces", 7)])
    async def test_an_approval_does_not_count_for_other_examples(self, chat, field, value):
        user = chat()
        await user.request()
        user.store.save_job({**user.job, field: value})
        assert "失效" in await user.press("核准")


def test_ordinary_parameters_are_accepted():
    """The names of parameters are free, only the keywords are not."""
    pattern = {"type": "array", "description": "d", "items": {"type": "string", "enum": ["$ref"]}, "minItems": 1}
    limit = {"type": "number", "description": "d", "minimum": 0, "default": 1}
    parameters = {"type": "object", "additionalProperties": False, "required": ["pattern"], "properties": {"pattern": pattern, "limit": limit}}
    found = {"impossible": "", "questions": [], "tool": {**TOOL, "parameters": parameters, "examples": [{"arguments": {"pattern": ["$ref"]}, "expected": 1}]}}
    assert problem_of_proposal(found, []) == ""


class TestVersions:
    async def test_a_change_is_a_new_version_and_the_old_one_stays_until_it_is_approved(self, chat):
        user = chat()
        user.store.enable("double", user.store.add_version({**TOOL, "source": "old program"}))
        await user.request("double 改成也接受負數")
        assert "- double：把數字加倍。需求：回傳兩倍" in user.agent.prompts("questions")[0]
        await user.press("核准")
        assert "old program" in user.agent.prompts("source")[0]
        assert user.store.enabled_tools()[0]["source"] == "old program"
        await user.press("啟用")
        assert user.store.enabled_tools()[0]["version"] == 2

        assert "GET /self-made-tools" in await user.workshop.ask_version("double", ToolContext("api", RoleRegistry.SUPERVISOR))
        told = await user.workshop.ask_version("double", ToolContext(CHAT, RoleRegistry.SUPERVISOR, user.notify))
        assert "不要列出選項" in told
        await user.press("第 1 版")
        assert user.store.enabled_tools()[0]["source"] == "old program"
        await user.workshop.ask_version("double", ToolContext(CHAT, RoleRegistry.SUPERVISOR, user.notify))
        await user.press("停用")
        assert user.enabled == []


class TestExamplesOfTheVersionInUse:
    """The user confirmed them once. A change may alter them on purpose, so they are not simply enforced."""

    CHANGE = {**TOOL, "examples": [], "requirements": ["回傳兩倍", "超過 50 回傳 0"]}

    @staticmethod
    def with_version(user, *known):
        user.store.enable("double", user.store.add_version({**TOOL, "source": "old program", "known": list(known)}))

    async def changed(self, chat, *programs, known, **options):
        user = chat(*programs, **{"proposals": [{"tool": self.CHANGE}], **options})
        self.with_version(user, *({"arguments": {"n": n}, "expected": expected} for n, expected in known))
        await user.request("修改 double")
        return user

    async def test_they_are_shown_checked_and_kept_for_the_next_change(self, chat):
        user = await self.changed(chat, known=[(3, 6), (4, 8)])
        assert user.said('舊版確認過的例子，新版的答案不同時會問你：\n- {"n": 3} → 6\n- {"n": 4} → 8')
        await user.press("核准")
        assert user.said("確認過答案的例子 2 題") and user.said('{"n": 4} → 8（確認過）')
        await user.press("啟用")
        assert [case["arguments"]["n"] for case in user.store.enabled_tools()[0]["known"]] == [3, 4]
        await user.request("再修改 double")
        # The message before the buttons. Two jobs of the same second have no fixed order, so the record is not used
        assert user.messages[-2].endswith("會問你：\n- {\"n\": 3} → 6\n- {\"n\": 4} → 8")

    async def test_a_changed_answer_is_shown_and_can_be_what_the_user_wants(self, chat):
        user = await self.changed(chat, "wrong_for_100", known=[(3, 6), (100, 200)], exams=[EXAM[:-1] + [case(15)]])
        await user.press("核准")
        assert user.buttons["options"] == ["新答案對", "舊答案對", "這題不算", BY_TEXT]
        assert user.said('輸入：{"n": 100}\n新答案：0\n舊答案：200')
        await user.press("新答案對")
        assert user.buttons["options"][0] == "啟用" and len(user.agent.prompts("source")) == 1
        await user.press("啟用")
        assert {"arguments": {"n": 100}, "expected": 0} in user.store.enabled_tools()[0]["known"]

    async def test_a_broken_answer_is_corrected(self, chat):
        user = await self.changed(chat, "wrong_for_100", "right", known=[(100, 200)])
        await user.press("核准")
        await user.press("舊答案對")
        assert "應該得到：200" in user.agent.prompts("source")[1]
        assert user.buttons["options"][0] == "啟用" and user.job["source"] == program("right")

    async def test_every_changed_answer_is_asked_about(self, chat):
        user = await self.changed(chat, "wrong", known=[(3, 6), (4, 8)], exams=[[case(n, n) for n in range(10, 16)]])
        await user.press("核准")
        await user.press("這題不算")
        assert user.said("新答案：3") and user.said("新答案：4")
        await user.press("新答案對")
        assert user.buttons["options"][0] == "啟用"
        await user.press("啟用")
        assert user.store.enabled_tools()[0]["known"] == [{"arguments": {"n": 4}, "expected": 4}]

    async def test_a_crash_is_not_a_new_answer(self, chat):
        user = await self.changed(chat, "broken_for_100", known=[(100, 200)])
        await user.press("核准")
        assert user.buttons["options"] == ["舊答案對", "這題不算", BY_TEXT]

    async def test_a_new_example_replaces_the_earlier_one(self, chat):
        changed = {**self.CHANGE, "examples": [{"arguments": {"n": 100}, "expected": 0}]}
        user = await self.changed(chat, "wrong_for_100", known=[(100, 200)], proposals=[{"tool": changed}], exams=[EXAM[:-1] + [case(15)]])
        assert user.job["earlier"] == [] and user.said('{"n": 100} → 0（舊版是 200）')
        await user.press("核准")
        assert user.buttons["options"][0] == "啟用"
        await user.press("啟用")
        assert user.store.enabled_tools()[0]["known"] == [{"arguments": {"n": 100}, "expected": 0}]

    async def test_a_program_that_ignored_the_change_does_not_make_them_a_demand(self, chat):
        """The first program gives the old answer for 100. The next one is right and must not be refused for it."""
        user = await self.changed(chat, "right", "zero_from_12", known=[(100, 200)], exams=[[*(case(n) for n in range(5, 10)), case(12, 0)]])
        await user.press("核准")
        await user.press("出題對")
        assert user.said("新答案：0\n舊答案：200") and len(user.agent.prompts("source")) == 2
        await user.press("新答案對")
        assert user.buttons["options"][0] == "啟用"

    async def test_another_version_in_use_needs_a_new_approval(self, chat):
        user = await self.changed(chat, known=[(3, 6)])
        self.with_version(user, {"arguments": {"n": 7}, "expected": 14})
        await user.press("核准")
        assert user.buttons["options"][0] == "核准" and not user.agent.prompts("source")
        assert user.messages[-2].startswith("使用中的版本和提出規格時不同") and '{"n": 7} → 14' in user.messages[-2]
        await user.press("核准")
        assert user.buttons["options"][0] == "啟用" and [item["arguments"]["n"] for item in user.job["results"]][0] == 7

    async def test_leaving_out_a_question_keeps_what_was_confirmed(self, chat):
        user = await self.changed(chat, known=[(100, 200)], exams=[EXAM[:-1] + [case(100, 0)]])
        await user.press("核准")
        assert user.said("出題的一方認為：0") and user.said("你在舊版確認過：200")
        await user.press("這題不算")
        await user.press("啟用")
        assert user.store.enabled_tools()[0]["known"] == [{"arguments": {"n": 100}, "expected": 200}]

    @pytest.mark.parametrize("writes, answer", [("right", "啟用"), ("wrong_for_100", "新答案對"), ("wrong_for_100", "這題不算")])
    async def test_a_version_changed_before_the_last_answer_is_noticed(self, chat, writes, answer):
        user = await self.changed(chat, writes, known=[(100, 200)])
        await user.press("核准")
        self.with_version(user, {"arguments": {"n": 7}, "expected": 14})
        in_use = user.store.enabled_tools()[0]["version"]
        assert "還沒有套用" in await user.press(answer)
        assert user.store.enabled_tools()[0]["version"] == in_use and "disputed" not in user.job
        assert user.buttons["options"][0] == "核准" and '{"n": 7} → 14' in user.messages[-2]

    async def test_a_new_exam_is_made_for_another_version(self, chat):
        """100 was left out of the exam, because the version in use had it. The next one does not."""
        user = await self.changed(chat, known=[(100, 200)])
        user.sandbox.available = False
        await user.press("核准")
        user.sandbox.available = True
        self.with_version(user, {"arguments": {"n": 7}, "expected": 14})
        await user.press("再試一次")
        assert user.job["status"] == "waiting"
        await user.press("核准")
        assert [item["arguments"]["n"] for item in user.job["results"]] == [7, 10, 11, 12, 13, 14, 100]

    async def test_work_from_before_the_update_can_be_repeated(self, chat, tmp_path):
        user = await self.changed(chat, known=[(3, 6)])
        old = {key: value for key, value in user.job.items() if key not in ("replaces", "earlier", "unusable")}
        user.store.save_job({**old, "status": "building", "specification_approved": "2026-12-23"})
        user.questions.take(user.buttons["code"], 0, CHAT)
        after = Chat(tmp_path, user.agent)
        await after.workshop.report_interrupted(lambda session_id: after.notify)
        await after.press("再試一次")
        assert after.buttons["options"][0] == "核准" and after.said("舊版確認過的例子")
        await after.press("核准")
        assert after.buttons["options"][0] == "啟用"

    async def test_the_agent_knows_the_parameters_to_keep(self, chat):
        user = await self.changed(chat, known=[(3, 6)])
        assert json.dumps(PARAMETERS, ensure_ascii=False) in user.agent.prompts("questions")[0]

    async def test_the_exam_does_not_repeat_them(self, chat):
        user = await self.changed(chat, known=[(100, 200)])
        await user.press("核准")
        assert [item["arguments"]["n"] for item in user.job["results"]] == [100, 10, 11, 12, 13, 14]

    async def test_a_program_that_ignored_the_change_is_noticed(self, chat):
        """It still gives the answer of the version in use, which alone would look right."""
        user = await self.changed(chat, "right", "wrong_for_100", known=[(100, 200)], exams=[EXAM[:-1] + [case(100, 0)]])
        await user.press("核准")
        assert user.buttons["options"][0] == "程式對" and user.said("出題的一方認為：0")
        await user.press("出題對")
        assert user.buttons["options"][0] == "啟用"
        assert user.job["known"] == [{"arguments": {"n": 100}, "expected": 0}]

    async def test_other_parameters_make_them_unusable_and_that_is_said(self, chat):
        user = chat()
        self.with_version(user, {"arguments": {"text": "3"}, "expected": 6})
        await user.request("修改 double")
        assert user.said("有 1 個確認過的例子不能再用") and not user.said("舊版確認過的例子")
        await user.press("核准")
        assert user.buttons["options"][0] == "啟用"

    async def test_versions_from_before_and_unused_ones_have_none(self, chat):
        user = chat()
        user.store.enable("double", user.store.add_version({**TOOL, "source": "old program"}))
        await user.request("修改 double")
        assert user.job["earlier"] == [] and user.job["unusable"] == 0
        user.store.disable("double")
        await user.request("修改 double")
        assert user.job["earlier"] == []

    async def test_repeating_after_a_failure_keeps_them(self, chat):
        user = await self.changed(chat, known=[(4, 8)])
        user.sandbox.available = False
        await user.press("核准")
        user.sandbox.available = True
        await user.press("再試一次")
        assert user.buttons["options"][0] == "啟用" and user.said('{"n": 4} → 8（確認過）')

    @pytest.mark.parametrize("approvals", [0, 1])
    async def test_refusing_a_change_says_what_stays_in_use(self, chat, approvals):
        user = await self.changed(chat, known=[(3, 6)])
        for _ in range(approvals):
            await user.press("核准")
        reply = await user.press(user.buttons["options"][-1])
        assert reply == "好，不改了。double 繼續使用第 1 版。"
        assert user.store.enabled_tools()[0]["version"] == 1
