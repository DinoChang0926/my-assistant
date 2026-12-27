"""Changes to the long-term memory. The model can only propose one, the user decides with a button.

A web page can talk the model into remembering something false, and that would influence every later conversation.
So the program asks, whatever the model says, and no model ever sees the code of a question.
"""
import asyncio
import json
import unicodedata
from typing import Callable, Optional

from src.core.interfaces import InvalidToolArguments, StatusCallback
from src.evolution.approvals import Questions
from src.memory.facts import Fact, FactStore
from src.utils.text import shorten

TEXT_LIMIT = 200
REMEMBER = "remember"
ANSWER_KIND = "memory"
"""Tells telegram_bot.py who handles the button."""

_NO, _KEEP_BOTH = "不用", "兩件都留"
_EXPIRED = "這個問題已經失效，沒有改變任何記憶。可以用 /memory 查看目前記住的事。"
_ASKED = "已經用按鈕問使用者，他按了才會生效。告訴他請按按鈕決定，不要說已經完成，之後也不要為同一件事再問。"
_MESSAGE_LIMIT = 3500
# Both are part of ordinary emoji
_JOINER, _EMOJI_STYLE = "\u200d", "\ufe0f"


class MemoryKeeper:
    def __init__(self, facts: FactStore, questions: Questions, mask: Callable[[str], str] = str):
        self._facts = facts
        self._questions = questions
        self._mask = mask

    # --- Proposed by the model --------------------------------------------

    async def propose(
        self, text: str, replaces: Optional[int], session_id: str, notify: Optional[StatusCallback], said: str = "",
    ) -> str:
        """Ask whether to remember this. ``said`` shows the user their own words. Returns what the model is told."""
        text = " ".join(text.split())
        if not text or len(text) > TEXT_LIMIT:
            raise InvalidToolArguments(f"text 必須有內容，最多 {TEXT_LIMIT} 字")
        if any(map(_is_invisible, text)):
            # The user would confirm something else than what is stored
            raise InvalidToolArguments("text 不能含有看不見的字元")
        if self._mask(text) != text:
            raise RuntimeError("內容含有已存的憑證，不能記進長期記憶")
        known = await asyncio.to_thread(self._facts.same_as, text)
        if known:
            return f"已經記得這件事（第 {known.number} 筆），不需要再記，也不用問使用者。"
        related = await asyncio.to_thread(self._facts.related_to, text)
        if replaces is not None:
            old = await self._existing(replaces, "replaces")
            related = [old, *(fact for fact in related if fact != old)]
        await self._ask(
            session_id, notify, about=f"remember {text}", text=self._describe_proposal(text, related, said),
            options=[*_updates(related), _KEEP_BOTH if related else "記住", _NO],
            action={"kind": "remember", "text": text, "related": [[fact.number, fact.text] for fact in related]},
        )
        return _ASKED

    async def propose_removal(self, number: int, session_id: str, notify: Optional[StatusCallback]) -> str:
        fact = await self._existing(number, "number")
        await self._ask(
            session_id, notify, about=f"forget {number}", text=f"要忘記這件事嗎？\n「{self._shown(fact)}」",
            options=["忘記", _NO], action={"kind": "forget", "fact": [fact.number, fact.text]},
        )
        return _ASKED

    # --- Requested by the user --------------------------------------------

    async def answer(self, code: str, option: int, session_id: str) -> str:
        """Act on a pressed button and return what to tell the user."""
        question = await asyncio.to_thread(self._questions.take, code, option, session_id)
        if question is None:
            return _EXPIRED
        return await asyncio.to_thread(self._apply, question["action"], question["options"][option], option, session_id)

    async def overview(self) -> list[str]:
        """Everything that is remembered, as messages short enough to send."""
        facts = await asyncio.to_thread(self._facts.all)
        if not facts:
            return ["目前沒有記住任何事。"]
        messages = ["我記住的事："]
        for line in [*(f"{fact.number}. {self._shown(fact)}（{fact.date}）" for fact in facts), "\n要刪除時輸入 /forget 加上編號。"]:
            if len(messages[-1]) + len(line) > _MESSAGE_LIMIT:
                messages.append(line[:_MESSAGE_LIMIT])
            else:
                messages[-1] += "\n" + line
        return messages

    async def forget(self, number: int, session_id: str, notify: StatusCallback) -> None:
        """The user typed this, so it happens at once. A button brings the fact back."""
        fact = await asyncio.to_thread(self._facts.find, number)
        if fact is None or not await asyncio.to_thread(self._facts.remove, fact):
            await notify(f"沒有編號 {number} 的記憶，可以用 /memory 查看。")
            return
        await self._ask(
            session_id, notify, about=f"restore {number}", text=f"已經忘記：「{self._shown(fact)}」",
            options=["復原"], action={"kind": "restore", "fact": [fact.number, fact.text]},
        )

    # ----------------------------------------------------------------------

    def _apply(self, action: dict, choice: str, option: int, session_id: str) -> str:
        if choice == _NO:
            return "好，沒有改變記憶。"
        if action["kind"] == "remember":
            return self._remember(action["text"], action["related"], option, session_id)
        fact = Fact(*action["fact"], saved=None)
        if action["kind"] == "forget":
            return "已經忘記。" if self._facts.remove(fact) else _EXPIRED
        return "已經復原。" if self._facts.restore(fact) else _EXPIRED

    def _remember(self, text: str, related: list[list], option: int, session_id: str) -> str:
        # A second question about the same thing may have been answered first
        if self._facts.same_as(text):
            return "已經記得這件事。"
        if option < len(related):
            replaced = self._facts.replace(Fact(*related[option], saved=None), text, session_id)
            return f"已經更新：「{text}」" if replaced else _EXPIRED
        self._facts.add(text, session_id)
        return f"已經記住：「{text}」"

    def _describe_proposal(self, text: str, related: list[Fact], said: str) -> str:
        lines = ["要長期記住這件事嗎？", f"「{text}」"]
        if said:
            lines.append(f"你說過：「{shorten(self._mask(said), TEXT_LIMIT)}」")
        if related:
            lines += ["", "已經記得的相關內容："]
            lines += [f"{place}. 「{self._shown(fact)}」（{fact.date}）" for place, fact in enumerate(related, 1)]
        return "\n".join(lines)

    def _shown(self, fact: Fact) -> str:
        # Facts of earlier versions can be longer than a message may be
        return shorten(self._mask(fact.text), TEXT_LIMIT)

    async def _existing(self, number: int, field: str) -> Fact:
        fact = await asyncio.to_thread(self._facts.find, number)
        if fact is None:
            raise InvalidToolArguments(f"{field} 必須是「你已經記得的事」裡的編號")
        return fact

    async def _ask(
        self, session_id: str, notify: Optional[StatusCallback], about: str, text: str, options: list[str], action: dict,
    ) -> None:
        if notify is None:
            raise RuntimeError("長期記憶要由使用者按按鈕確認，只能在 Telegram 的對話裡使用。這次沒有改變")
        code = await asyncio.to_thread(self._questions.ask, session_id, f"{session_id} {about}", text, options, action)
        # telegram_bot.py recognises this form and turns it into buttons
        await notify(json.dumps(
            {"__type": "inline_keyboard", "text": text, "options": options, "code": code, "kind": ANSWER_KIND}, ensure_ascii=False))


def _is_invisible(character: str) -> bool:
    if character in (_JOINER, _EMOJI_STYLE):
        return False
    # From U+E0000 on there are only tags, variation selectors and private characters
    return (unicodedata.category(character) in ("Cc", "Cf", "Co", "Cs")
            or "\ufe00" <= character <= "\ufe0e" or ord(character) >= 0xE0000)


def _updates(related: list[Fact]) -> list[str]:
    return ["更新"] if len(related) == 1 else [f"更新第 {place} 件" for place in range(1, len(related) + 1)]

