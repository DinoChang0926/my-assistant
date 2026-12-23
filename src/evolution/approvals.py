"""Questions that only the user can answer.

No model ever sees the code of a question, so none can answer one. A button carries the code and
the program handles it directly, without asking a model what the user meant.
"""
import secrets
from pathlib import Path
from typing import Optional

from src.evolution.store import now
from src.utils.json_store import read_json, update_json

# With this option the next message of the user is the answer. It can explain or change something, but never approve.
BY_TEXT = "用文字說明"


class Questions:
    def __init__(self, path: Path):
        self._path = path

    def ask(self, session_id: str, about: str, text: str, options: list[str], action: dict) -> str:
        """Store a question and return its code. An older question about the same thing stops being valid."""
        code = secrets.token_urlsafe(16)
        with update_json(self._path, {}) as questions:
            for old in [key for key, question in questions.items() if question["about"] == about]:
                del questions[old]
            questions[code] = {
                "session_id": session_id, "about": about, "text": text, "options": options, "action": action, "asked": now(),
            }
        return code

    def take(self, code: str, option: int, session_id: Optional[str]) -> Optional[dict]:
        """Return the question and forget it, so it is answered at most once. None if it cannot be answered.

        A ``session_id`` restricts the answer to the conversation that was asked. The option BY_TEXT forgets
        nothing: the question then waits for the text, and its buttons keep working.
        """
        if code not in self.pending():
            return None
        with update_json(self._path, {}) as questions:
            question = questions.get(code)
            if question is None or not 0 <= option < len(question["options"]) or not _may_answer(question, session_id):
                return None
            # Whatever the user pressed last is what they are busy with
            for other in questions.values():
                if other["session_id"] == question["session_id"]:
                    other.pop("waits_for_text", None)
            if question["options"][option] != BY_TEXT:
                return questions.pop(code)
            question["waits_for_text"] = True
            return question

    def take_text(self, code: str, session_id: Optional[str]) -> Optional[dict]:
        """The same for an answer in words."""
        if code not in self.pending():
            return None
        with update_json(self._path, {}) as questions:
            question = questions.get(code)
            if question is None or BY_TEXT not in question["options"] or not _may_answer(question, session_id):
                return None
            return questions.pop(code)

    def waiting_for_text(self, session_id: str) -> Optional[str]:
        """The code of the question that the next message of this conversation answers."""
        found = (code for code, question in self.pending().items() if question["session_id"] == session_id and question.get("waits_for_text"))
        return next(found, None)

    def pending(self) -> dict:
        return read_json(self._path, {})


def _may_answer(question: dict, session_id: Optional[str]) -> bool:
    return session_id is None or session_id == question["session_id"]
