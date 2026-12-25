"""Makes new tools, one step after the other. The program decides the order; the coding agent only does the current step.

    propose -> [questions to the user] -> [approval] -> exam, by a separate conversation -> write, run, correct
    -> [the user judges where the program differs from the exam or the version in use] -> [approval of the real results] -> in use

What the agent says about its own program counts for nothing: every result shown to the user comes from the sandbox.
"""
import asyncio
import hashlib
import logging
import uuid
from datetime import datetime
from typing import Awaitable, Callable, Optional

from src.core.interfaces import AgentAnswer, CodingAgent, CodingAgentError, StatusCallback, ToolContext
from src.core.replies import MAKE_TOOL
from src.core.roles import RoleRegistry
from src.evolution.approvals import BY_TEXT, Questions
from src.evolution.assignments import (
    EXAM_FORM, PROGRAM_FORM, PROPOSAL_FORM, ask_for_exam, ask_for_program, ask_for_proposal, tell_answers, tell_change, tell_failures,
)
from src.evolution.checks import fits, problem_of_exam, problem_of_program, problem_of_proposal, same_value, to_json
from src.evolution.messages import (
    describe_changed_answer, describe_dispute, describe_failures, describe_proposal, describe_question, describe_results, is_right,
)
from src.evolution.sandbox import Sandbox, SandboxUnavailable
from src.evolution.store import ToolStore, now
from src.tools.toolbox import Toolbox

logger = logging.getLogger(__name__)

CHOOSE_TOOL_VERSION = "choose_tool_version"
VERSIONS = 3
_ANSWERS = 3
_MESSAGE_LIMIT = 3500
_VERSIONS_OFFERED = 6
_JOBS_CHECKED = 50
_SENDING_ATTEMPTS, _SENDING_PAUSE_SECONDS = 3, 2
# What the user sees and decides on. An approval only counts for exactly this content
_CONTENT_FIELDS = ("tool", "replaces", "known", "earlier", "unusable", "exam", "source", "questions", "disputed")

SEEN_THROUGH_API = "告訴使用者：這個對話收不到通知，進度和要回答的問題請從 GET /self-made-tools 查看。"
_BUSY = "正在製作另一個工具，請等它完成。"
_EXPIRED = "這個問題已經失效，可能回答過了，或內容後來有變動。"
_PROGRAM_IS_RIGHT, _EXAM_IS_RIGHT, _LEAVE_OUT = "程式對", "出題對", "這題不算"
_NEW_IS_RIGHT, _EARLIER_IS_RIGHT = "新答案對", "舊答案對"


class WorkshopError(Exception):
    """The tool could not be made. The message is shown to the user."""


class Workshop:
    """Works on one tool at a time, in the background, because it takes longer than a turn of the conversation."""

    def __init__(self, agent: CodingAgent, sandbox: Sandbox, store: ToolStore, questions: Questions, other_tools: Toolbox,
                 mask: Callable[[str], str] = str, on_change: Callable[[Optional[StatusCallback]], None] = lambda notify: None):
        self._agent = agent
        self._sandbox = sandbox
        self._store = store
        self._questions = questions
        self._other_tools = other_tools
        self._mask = mask
        # Called after another version is in use, or none
        self._on_change = on_change
        self._task: Optional[asyncio.Task] = None
        self._current: Optional[str] = None
        # Held from the check that nothing is running until the work of an answer has begun
        self._answering = asyncio.Lock()

    @property
    def busy(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self, request: str, context: ToolContext) -> str:
        """Begin a new tool. The user is asked in the conversation when there is something to decide."""
        if self.busy or self._answering.locked():
            raise RuntimeError(_BUSY)
        job = {
            # Sorts by time
            "id": f"{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}",
            "session_id": context.session_id, "request": request, "created": now(), "status": "preparing",
            "conversation": None, "decisions": [], "log": [],
        }
        self._begin(job, self._propose_first(job, context.status_callback), context.status_callback)
        return job["id"]

    async def wait(self) -> None:
        """Until the current work is done. It reports its own problems."""
        if self._task:
            await asyncio.gather(self._task, return_exceptions=True)

    async def stop(self) -> None:
        async with self._answering:
            if self.busy:
                self._task.cancel()
                await self.wait()

    async def report_interrupted(self, notify_for: Callable[[str], Optional[StatusCallback]]) -> None:
        """After a start: work that ended without a word, because the program was killed, is told and can be repeated."""
        async with self._answering:
            try:
                asked = {question.get("action", {}).get("job") for question in (await asyncio.to_thread(self._questions.pending)).values()}
                for job in await asyncio.to_thread(self._store.recent_jobs, _JOBS_CHECKED):
                    # Saved as waiting, but without a question: the answer was taken and then nothing was saved any more
                    if job.get("status") in ("preparing", "building", "waiting") and job["id"] not in (*asked, self._current):
                        await self._fail(job, "服務曾經突然中斷，沒有做完。", notify_for(job["session_id"]))
            except Exception as error:
                # Called while the assistant starts, which must go on whatever the files contain
                logger.error("[Workshop] Interrupted work cannot be looked up: %s", type(error).__name__)

    # --- Answers of the user ----------------------------------------------

    async def answer(self, code: str, option: int, session_id: Optional[str], notify: Optional[StatusCallback]) -> str:
        """Act on a pressed button and return what to tell the user."""
        async with self._answering:
            return await self._answer(code, option, session_id, notify)

    async def _answer(self, code: str, option: int, session_id: Optional[str], notify: Optional[StatusCallback]) -> str:
        if self.busy:
            return _BUSY + "之後再按一次。"
        question = await asyncio.to_thread(self._questions.take, code, option, session_id)
        if question is None:
            return _EXPIRED
        choice, action = question["options"][option], question["action"]
        if choice == BY_TEXT:
            return "請直接輸入，你的下一則訊息會交給製作流程，不會當成一般對話。改變主意的話，原本的按鈕還能按。"
        if action["kind"] == "choose_version":
            reply = await asyncio.to_thread(self._choose_version, action["name"], action["versions"][option])
            self._on_change(notify)
            return reply
        if action["kind"] == "show_again":
            return await self._show_again(action["code"], notify)
        job = await self._job_of(action)
        if job is None:
            return _EXPIRED
        await self._log(job, "使用者的回答", f"{question['text']}\n{choice}")
        if action["kind"] == "unclear":
            return self._settle_question(job, job["questions"][0]["options"][option], notify)
        about_the_program = action["kind"] == "disputed" or (action["kind"] == "enable" and option == 0)
        if about_the_program and await self._is_outdated(job):
            self._begin(job, self._renew_approval(job, notify), notify)
            return "使用中的版本已經換過，所以還沒有套用。會請你再確認一次規格。"
        if action["kind"] == "disputed":
            return self._settle_dispute(job, choice, notify)
        if option != 0:
            job["status"] = "declined"
            await self._save(job)
            in_use = await self._in_use(job["tool"]["name"])
            return f"好，不改了。{in_use['name']} 繼續使用第 {in_use['version']} 版。" if in_use else "好，這個工具不做了。"
        if action["kind"] == "specification":
            job["specification_approved"] = now()
            self._begin(job, self._build(job, notify), notify)
            return "開始寫程式並測試，完成後會通知你。這可能要幾分鐘。"
        await asyncio.to_thread(self._store.enable, job["tool"]["name"], job["version"])
        self._on_change(notify)
        job["status"] = "enabled"
        await self._save(job)
        return f"已啟用 {job['tool']['name']} 第 {job['version']} 版，現在就可以用。"

    async def hear(self, text: str, session_id: str, notify: Optional[StatusCallback]) -> Optional[str]:
        """A message of the user. None if it does not belong to a question, so it is part of the normal conversation."""
        if self.busy:
            return None
        try:
            code = await asyncio.to_thread(self._questions.waiting_for_text, session_id)
        except (OSError, ValueError) as error:
            # A damaged file must not take the normal conversation down with it
            logger.error("[Workshop] The questions cannot be read: %s", type(error).__name__)
            return None
        return await self.answer_in_words(code, text, session_id, notify) if code else None

    async def answer_in_words(self, code: str, text: str, session_id: Optional[str], notify: Optional[StatusCallback]) -> str:
        """Words explain or change something. They never approve: a change leads to a new proposal."""
        async with self._answering:
            return await self._answer_in_words(code, self._mask(text), session_id, notify)

    async def _answer_in_words(self, code: str, text: str, session_id: Optional[str], notify: Optional[StatusCallback]) -> str:
        if self.busy:
            return _BUSY + "之後再回答一次。"
        question = await asyncio.to_thread(self._questions.take_text, code, session_id)
        job = await self._job_of(question["action"]) if question else None
        if job is None:
            return _EXPIRED
        await self._log(job, "使用者的回答", f"{question['text']}\n{text}")
        kind = question["action"]["kind"]
        if kind == "unclear":
            return self._settle_question(job, text, notify)
        about = f"針對輸入 {to_json(job['disputed']['arguments'])}：" if kind == "disputed" else ""
        job["decisions"].append({"question": "使用者要求調整：", "answer": about + text})
        self._begin(job, self._propose(job, tell_change(job["decisions"]), notify), notify)
        return "收到，會依你說的調整，再請你確認一次。"

    async def ask_version(self, name: str, context: ToolContext) -> str:
        """Let the user pick the version to use, or none."""
        entry = (await asyncio.to_thread(self._store.overview)).get(name)
        if entry is None:
            raise LookupError(f"沒有名為 {name} 的自製工具")
        versions = [int(number) for number in entry["approved"]][-_VERSIONS_OFFERED:]
        current = f"第 {entry['enabled']} 版" if entry["enabled"] else "停用"
        await self._ask(
            context.session_id, context.status_callback, f"version:{name}", f"{name} 目前是{current}。要改用哪一個？",
            [*(f"第 {number} 版" for number in versions), "停用"],
            {"kind": "choose_version", "name": name, "versions": [*versions, None]},
        )
        if context.status_callback is None:
            return f"問題已經準備好。{SEEN_THROUGH_API}"
        return "已傳送按鈕，還沒有改變。不要列出選項，只要回覆使用者：「請按上面的按鈕選擇。」"

    def pending_questions(self) -> dict:
        return self._questions.pending()

    async def _show_again(self, code: str, notify: Optional[StatusCallback]) -> str:
        question = (await asyncio.to_thread(self._questions.pending)).get(code)
        if question is None:
            return _EXPIRED
        await self._send_question(code, question, notify)
        return "已經再傳一次。"

    def _choose_version(self, name: str, version: Optional[int]) -> str:
        if version is None:
            self._store.disable(name)
            return f"已停用 {name}。"
        self._store.enable(name, version)
        return f"{name} 改用第 {version} 版。"

    def _settle_question(self, job: dict, answer: str, notify: Optional[StatusCallback]) -> str:
        question = job["questions"].pop(0)
        settled = {"question": question["question"], "answer": answer}
        job["answers"].append(settled)
        job["decisions"].append(settled)
        if job["questions"]:
            work = self._ask_next_question(job, notify)
        else:
            work = self._propose(job, tell_answers(job["answers"]), notify)
        self._begin(job, work, notify)
        return "收到。"

    def _settle_dispute(self, job: dict, choice: str, notify: Optional[StatusCallback]) -> str:
        """An answer the user decided on is as good as an example of the user."""
        item = job.pop("disputed")
        job["versions_written"] = 0
        job["exam"] = [case for case in job["exam"] if not _is_among(case, [item])]
        # Leaving out a question of the exam does not take back what the user confirmed for the same input
        job["earlier"] = [case for case in job["earlier"] if not _is_among(case, [item], with_answer=choice == _LEAVE_OUT)]
        if choice != _LEAVE_OUT:
            right = item["result"] if choice in (_PROGRAM_IS_RIGHT, _NEW_IS_RIGHT) else item["expected"]
            job["known"].append({"arguments": item["arguments"], "expected": right})
            job["decisions"].append({"question": f"輸入 {to_json(item['arguments'])} 的答案：", "answer": to_json(right)})
        self._begin(job, self._compare(job, notify), notify)
        return "收到。"

    # --- Before the approval ----------------------------------------------

    async def _propose_first(self, job: dict, notify: Optional[StatusCallback]) -> None:
        # Saved at once, so the work can be seen before the first answer arrives
        await self._log(job, "要求", job["request"])
        own_tools = await asyncio.to_thread(self._store.enabled_tools)
        await self._propose(job, ask_for_proposal(job["request"], own_tools), notify)

    async def _propose(self, job: dict, message: str, notify: Optional[StatusCallback]) -> None:
        """Ends with a question to the user in any case."""
        job["status"] = "preparing"
        # Whatever was made for an earlier proposal does not count for this one
        for field in (*_CONTENT_FIELDS, "specification_approved", "version", "results"):
            job.pop(field, None)
        await self._save(job)
        others = await self._other_tools.open(ToolContext(job["session_id"], RoleRegistry.SUPERVISOR, notify))
        taken = {MAKE_TOOL, CHOOSE_TOOL_VERSION, *(spec.name for spec in others.specs)}
        found = await self._work(job, "提案", message, PROPOSAL_FORM, lambda content: problem_of_proposal(content, taken))
        if found["impossible"]:
            raise WorkshopError(found["impossible"])
        if found["questions"]:
            job.update(questions=found["questions"], answers=[])
            await self._ask_next_question(job, notify)
            return
        job.update(tool=found["tool"], known=found["tool"].pop("examples"))
        await self._ask_for_approval(job, notify)

    async def _ask_for_approval(self, job: dict, notify: Optional[StatusCallback], reason: str = "") -> None:
        await self._take_over_examples(job)
        await self._ask_about(
            job, notify, "specification", reason + describe_proposal(job), "規則和做法都對嗎？核准後才會開始寫程式。", ["核准", BY_TEXT, "不要做"],
        )

    async def _is_outdated(self, job: dict) -> bool:
        """Another version is in use than the one this was made to replace. Also true for work from before this was recorded."""
        return job.get("replaces", "unknown") != (await self._in_use(job["tool"]["name"])).get("version")

    async def _renew_approval(self, job: dict, notify: Optional[StatusCallback]) -> None:
        # The exam leaves out what the other version had confirmed
        for field in ("exam", "disputed", "specification_approved"):
            job.pop(field, None)
        job["status"] = "preparing"
        await self._ask_for_approval(job, notify, "使用中的版本和提出規格時不同，請再確認一次。\n\n")

    async def _take_over_examples(self, job: dict) -> None:
        """What the user confirmed for the version in use. Never mixed with the known answers while the tool is made:
        a program that ignored the change gives the old answer too, which must not become a demand on the next one.
        """
        in_use = await self._in_use(job["tool"]["name"])
        confirmed = in_use.get("known", [])
        open_ones = [case for case in confirmed if not _is_among(case, job["known"])]
        job["replaces"] = in_use.get("version")
        job["known"] = [
            {**_case(new), **{"before": old["expected"] for old in confirmed if _is_among(new, [old]) and not _is_among(new, [old], with_answer=True)}}
            for new in job["known"]
        ]
        job["earlier"] = [case for case in open_ones if fits(case["arguments"], job["tool"]["parameters"])]
        job["unusable"] = len(open_ones) - len(job["earlier"])

    async def _ask_next_question(self, job: dict, notify: Optional[StatusCallback]) -> None:
        letters = list("ABCD"[:len(job["questions"][0]["options"])])
        await self._ask_about(job, notify, "unclear", describe_question(job), "選哪一個？", [*letters, BY_TEXT])

    # --- After the approval -----------------------------------------------

    async def _build(self, job: dict, notify: Optional[StatusCallback]) -> None:
        if await self._is_outdated(job):
            await self._renew_approval(job, notify)
            return
        job.update(status="building", versions_written=0)
        await self._save(job)
        tool = job["tool"]
        if "exam" not in job:
            # A new conversation, so it does not know how the other one understood the request
            answer = await self._ask_agent(job, "出題", ask_for_exam(job), EXAM_FORM, lambda content: problem_of_exam(content["cases"], tool), None)
            # A different answer than the version in use stays: it shows a program that ignored the change
            job["exam"] = [
                case for case in answer.content["cases"]
                if not _is_among(case, job["known"]) and not _is_among(case, job["earlier"], with_answer=True)
            ]
        await self._write(job, ask_for_program(job, (await self._in_use(tool["name"])).get("source", "")))
        await self._compare(job, notify)

    async def _write(self, job: dict, message: str, failures: tuple[dict, ...] | list[dict] = ()) -> None:
        """Until every known answer is right. The agent is told what really happened, never what is in the exam.

        The versions are counted until the user decides something, because a program with changing results
        can pass here and fail right after.
        """
        while job["versions_written"] < VERSIONS:
            job["versions_written"] += 1
            found = await self._work(
                job, "程式", message, PROGRAM_FORM, lambda content: problem_of_program(content["source"], job["tool"]["parameters"]),
            )
            job["source"] = found["source"]
            failures = [item for item in await self._run_all(job, job["known"], trace=True) if not is_right(item)]
            await self._log(job, "確認過的例子", f"通過 {len(job['known']) - len(failures)}/{len(job['known'])}")
            if not failures:
                return
            message = tell_failures(failures)
        raise WorkshopError(f"寫了 {VERSIONS} 版都沒有通過，最後一版的實際結果：\n\n{describe_failures(failures)}")

    async def _compare(self, job: dict, notify: Optional[StatusCallback]) -> None:
        """Differences go to the user one by one, because nobody else knows which side is right."""
        job["status"] = "building"
        await self._save(job)
        earlier = await self._run_all(job, job["earlier"])
        if earlier:
            await self._log(job, "舊版確認過的例子", f"一致 {sum(map(is_right, earlier))}/{len(earlier)}")
        if changed := next((item for item in earlier if not is_right(item)), None):
            job["disputed"] = changed
            choices = [_EARLIER_IS_RIGHT, _LEAVE_OUT, BY_TEXT]
            if changed["error"] is None:
                choices.insert(0, _NEW_IS_RIGHT)
            await self._ask_about(job, notify, "disputed", describe_changed_answer(job), "哪一個答案才對？", choices)
            return
        exam = await self._run_all(job, job["exam"])
        disputed = [item for item in exam if not is_right(item)]
        await self._log(job, "獨立出的題目", f"一致 {len(exam) - len(disputed)}/{len(exam)}")
        if disputed:
            job["disputed"] = item = disputed[0]
            choices = [_EXAM_IS_RIGHT, _LEAVE_OUT, BY_TEXT]
            if item["error"] is None:
                choices.insert(0, _PROGRAM_IS_RIGHT)
            await self._ask_about(job, notify, "disputed", describe_dispute(job), "哪一邊才對？", choices)
            return
        known = await self._run_all(job, job["known"], trace=True)
        if failures := [item for item in known if not is_right(item)]:
            await self._write(job, tell_failures(failures), failures)
            await self._compare(job, notify)
            return
        job["results"] = [*known, *earlier, *exam]
        await self._offer(job, notify)

    async def _offer(self, job: dict, notify: Optional[StatusCallback]) -> None:
        version = {field: job[field] for field in ("request", "decisions", "exam", "source", "specification_approved")}
        version["known"] = [_case(case) for case in job["known"] + job["earlier"]]
        job["version"] = await asyncio.to_thread(self._store.add_version, {**job["tool"], **version, "job": job["id"]})
        name = f"{job['tool']['name']} 第 {job['version']} 版"
        await self._ask_about(job, notify, "enable", describe_results(job), f"要啟用 {name}嗎？", ["啟用", BY_TEXT, "不要"])

    async def _run_all(self, job: dict, cases: list[dict], trace: bool = False) -> list[dict]:
        """Compared by the caller and not in the sandbox, which never receives the expected answers."""
        items = []
        for case in cases:
            run = await self._sandbox.run(job["source"], case["arguments"], trace=trace)
            items.append({**case, "result": run.result, "error": run.error, "trace": run.trace})
        return items

    # --- Shared -----------------------------------------------------------

    async def _in_use(self, name: str) -> dict:
        """The version of a tool that is in use, or an empty one."""
        tools = await asyncio.to_thread(self._store.enabled_tools)
        return next((tool for tool in tools if tool["name"] == name), {})

    async def _work(self, job: dict, step: str, message: str, form: dict, problem_of: Callable[[dict], str]) -> dict:
        """In the conversation that proposes and writes the tool."""
        answer = await self._ask_agent(job, step, message, form, problem_of, job["conversation"])
        job["conversation"] = answer.conversation
        return answer.content

    async def _ask_agent(
        self, job: dict, step: str, message: str, form: dict, problem_of: Callable[[dict], str], conversation: Optional[str]
    ) -> AgentAnswer:
        for _ in range(_ANSWERS):
            answer = await self._agent.ask(message, form, conversation)
            conversation = answer.conversation
            await self._log(job, step, to_json(answer.content))
            problem = problem_of(answer.content)
            if not problem:
                return answer
            await self._log(job, "退回", problem)
            message = f"這份答案不能用：{problem}。請修正，重新給完整的答案。"
        raise WorkshopError(f"「{step}」這一步試了 {_ANSWERS} 次都不能用：{problem}")

    def _begin(self, job: dict, work: Awaitable[None], notify: Optional[StatusCallback]) -> None:
        self._current = job["id"]
        self._task = asyncio.create_task(self._guard(job, work, notify))

    async def _guard(self, job: dict, work: Awaitable[None], notify: Optional[StatusCallback]) -> None:
        """Nobody awaits the task, so every way it can end has to reach the user from here."""
        try:
            await work
            return
        except asyncio.CancelledError:
            reason = "服務正在關閉，製作中斷了。"
        except (WorkshopError, SandboxUnavailable, CodingAgentError) as error:
            reason = str(error)
        except Exception as error:
            # The message can quote what the user wrote
            logger.error("[Workshop] Job %s failed: %s", job["id"], type(error).__name__)
            reason = f"發生未預期的錯誤（{type(error).__name__}）。"
        await self._fail(job, reason, notify)

    async def _fail(self, job: dict, reason: str, notify: Optional[StatusCallback]) -> None:
        job["status"] = "failed"
        try:
            await self._log(job, "失敗", reason)
            if "specification_approved" in job:
                await self._ask_about(
                    job, notify, "specification", f"{job['tool']['name']} 沒有做成：{reason}", "要用同樣的規格再試一次嗎？",
                    ["再試一次", BY_TEXT, "不要"],
                )
                return
        except (OSError, ValueError) as error:
            logger.error("[Workshop] Job %s cannot be saved: %s", job["id"], type(error).__name__)
        await _say(notify, f"工具沒有做成：{reason}")

    async def _job_of(self, action: dict) -> Optional[dict]:
        """None if the content is not what the user saw when the question was asked."""
        job = await asyncio.to_thread(self._store.read_job, action["job"]) if "job" in action else None
        return job if job and _fingerprint(job) == action["content"] else None

    async def _ask_about(self, job: dict, notify: Optional[StatusCallback], kind: str, text: str, question: str, options: list[str]) -> None:
        if job["status"] != "failed":
            job["status"] = "waiting"
        await self._save(job)
        action = {"kind": kind, "job": job["id"], "content": _fingerprint(job)}
        await self._ask(job["session_id"], notify, f"job:{job['id']}", question, options, action, text)

    async def _ask(
        self, session_id: str, notify: Optional[StatusCallback], about: str, question: str, options: list[str], action: dict, context: str = ""
    ) -> None:
        text = f"{context}\n\n{question}".strip()
        code = await asyncio.to_thread(self._questions.ask, session_id, about, text, options, action)
        await self._send_question(code, {"session_id": session_id, "about": about, "text": text, "options": options}, notify)

    async def _send_question(self, code: str, asked: dict, notify: Optional[StatusCallback]) -> None:
        """The buttons only follow if everything they are about has arrived."""
        context, _, question = asked["text"].rpartition("\n\n")
        options = asked["options"]
        if context and not await _say(notify, context):
            question, options = "有一段內容沒有傳到，看完整之前先不要決定。", ["再傳一次"]
            code = await asyncio.to_thread(
                self._questions.ask, asked["session_id"], f"show:{asked['about']}", question, options, {"kind": "show_again", "code": code})
        # telegram_bot.py recognises this form and turns it into buttons
        await _say(notify, to_json({"__type": "inline_keyboard", "text": question, "options": options, "code": code}))

    async def _log(self, job: dict, step: str, text: str) -> None:
        job["log"].append({"time": now(), "step": step, "text": text})
        logger.info("[Workshop] job=%s step=%s", job["id"], step)
        await self._save(job)

    async def _save(self, job: dict) -> None:
        await asyncio.to_thread(self._store.save_job, job)


def _case(item: dict) -> dict:
    return {field: item[field] for field in ("arguments", "expected")}


def _is_among(case: dict, others: list[dict], with_answer: bool = False) -> bool:
    fields = ("arguments", "expected") if with_answer else ("arguments",)
    return any(all(same_value(case[field], other[field]) for field in fields) for other in others)


def _fingerprint(job: dict) -> str:
    return hashlib.sha256(to_json([job.get(field) for field in _CONTENT_FIELDS]).encode("utf-8")).hexdigest()


async def _say(notify: Optional[StatusCallback], text: str) -> bool:
    """Nothing is cut off: the user decides on what is shown here. Without a chat the question can be read through the API.

    False if a part did not arrive.
    """
    if notify is None:
        return True
    return all([await _deliver(notify, text[start:start + _MESSAGE_LIMIT]) for start in range(0, len(text), _MESSAGE_LIMIT)])


async def _deliver(notify: StatusCallback, part: str) -> bool:
    for attempt in range(_SENDING_ATTEMPTS):
        try:
            await notify(part)
            return True
        except Exception as error:
            logger.error("[Workshop] The user could not be told: %s", type(error).__name__)
        if attempt + 1 < _SENDING_ATTEMPTS:
            await asyncio.sleep(_SENDING_PAUSE_SECONDS)
    return False
