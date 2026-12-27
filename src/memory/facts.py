"""What the assistant remembers for good: short sentences, each with a number, a date and where it came from.

Nothing here asks the user. ``keeper.py`` does that before it changes anything.
"""
import json
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from src.utils.json_store import read_json, update_json

_REMINDER_PREFIX = "reminder_"
_MEMO_PREFIX = "memo_"
_RELATED_SHOWN = 3
# Share of the shorter text's pairs of characters. A wrong hit only shows one sentence more to the user.
_RELATED_FROM = 0.3
# Nearly every sentence begins with one of these, so they say nothing about the subject
_WITHOUT_MEANING = ("使用者", "我的", "我")
# Signs such as + # - and the decimal point do make a difference: C# and C++, 1.5 and 15
_PUNCTUATION = str.maketrans("", "", " \t\n,;!?。、「」")


@dataclass(frozen=True)
class Fact:
    number: int
    text: str
    saved: Optional[str]
    """ISO time, or None for facts from before dates were kept."""

    @property
    def date(self) -> str:
        return self.saved[:10] if self.saved else "日期不明"


class FactStore:
    """Replaced and removed texts stay in the file, so a wrong change can be undone."""

    def __init__(self, storage_path: Path):
        self._file = storage_path / "memories.json"
        # Earlier versions kept facts there, between the reminders. It is only read.
        self._earlier_file = storage_path / "local_memory.json"

    def all(self) -> list[Fact]:
        """Oldest first."""
        return [_fact(entry) for entry in _checked(read_json(self._file, self._first_content()))["facts"]]

    def find(self, number: int) -> Optional[Fact]:
        return next((fact for fact in self.all() if fact.number == number), None)

    def same_as(self, text: str) -> Optional[Fact]:
        return next((fact for fact in self.all() if comparable(fact.text) == comparable(text)), None)

    def related_to(self, text: str) -> list[Fact]:
        """Facts in similar words, the most similar first. Other words for the same thing are not recognised."""
        rated = [(_likeness(fact.text, text), fact) for fact in self.all()]
        rated = sorted((pair for pair in rated if pair[0] >= _RELATED_FROM), key=lambda pair: pair[0], reverse=True)
        return [fact for _, fact in rated[:_RELATED_SHOWN]]

    def add(self, text: str, source: str) -> Fact:
        with update_json(self._file, self._first_content()) as content:
            _checked(content)["last"] += 1
            entry = {"number": content["last"], "text": text, "saved": _now(), "source": source, "earlier": []}
            content["facts"].append(entry)
        return _fact(entry)

    def replace(self, old: Fact, text: str, source: str) -> bool:
        """False if the fact is not what it was any more."""
        with update_json(self._file, self._first_content()) as content:
            entry = _entry_of(old, _checked(content)["facts"])
            if entry is None:
                return False
            entry["earlier"].append({"text": entry["text"], "saved": entry["saved"], "source": entry["source"], "replaced": _now()})
            entry.update(text=text, saved=_now(), source=source)
            # The newest facts are the last ones to be left out of the prompt
            content["facts"].remove(entry)
            content["facts"].append(entry)
        return True

    def remove(self, old: Fact) -> bool:
        return self._move(old, "facts", "removed")

    def restore(self, old: Fact) -> bool:
        return self._move(old, "removed", "facts")

    def _move(self, fact: Fact, origin: str, target: str) -> bool:
        with update_json(self._file, self._first_content()) as content:
            entry = _entry_of(fact, _checked(content)[origin])
            if entry is None:
                return False
            content[origin].remove(entry)
            content[target].append(entry)
        return True

    def _first_content(self) -> dict:
        """What the file starts with: the facts of an earlier version. Saved together with the first change."""
        if self._file.exists():
            return {}
        facts = [
            {"number": number, "text": _sentence(name, value), "saved": None, "source": "earlier version", "earlier": []}
            for number, (name, value) in enumerate(
                ((name, value) for name, value in read_json(self._earlier_file, {}).items() if not name.startswith(_REMINDER_PREFIX)), 1)
        ]
        return {"last": len(facts), "facts": facts, "removed": []}


def _checked(content: dict) -> dict:
    if not (isinstance(content.get("facts"), list) and isinstance(content.get("removed"), list) and isinstance(content.get("last"), int)):
        raise ValueError("memories.json 的內容格式不符")
    return content


def _entry_of(fact: Fact, entries: list[dict]) -> Optional[dict]:
    return next((entry for entry in entries if entry["number"] == fact.number and entry["text"] == fact.text), None)


def _fact(entry: dict) -> Fact:
    return Fact(entry["number"], entry["text"], entry["saved"])


def _sentence(name: str, value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if name.startswith(_MEMO_PREFIX) else f"{name}：{text}"


def comparable(text: str) -> str:
    """The same for texts that only differ in punctuation, spaces, width or case."""
    return _without_subject(unicodedata.normalize("NFKC", text).casefold().translate(_PUNCTUATION).rstrip("."))


def _plain(text: str) -> str:
    """Only letters and digits. Enough to find something similar, but not to call it the same."""
    return _without_subject("".join(character for character in unicodedata.normalize("NFKC", text).casefold() if character.isalnum()))


def _without_subject(text: str) -> str:
    for word in _WITHOUT_MEANING:
        text = text.removeprefix(word)
    return text


def _likeness(one: str, other: str) -> float:
    pairs = [{text[place:place + 2] for place in range(max(len(text) - 1, 1))} for text in (_plain(one), _plain(other))]
    return len(pairs[0] & pairs[1]) / min(map(len, pairs))


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")
