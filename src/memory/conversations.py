"""Conversation history on disk: one JSON Lines file per session, one line per turn."""
import asyncio
import hashlib
import json
import logging
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Iterator, Optional, Sequence

from src.memory.turns import without_failed_calls
from src.utils.text import links_in_json, shorten

logger = logging.getLogger(__name__)

_STORED_RESULT_CHARACTERS = 500
_NEW_CONVERSATION = "new_conversation"
SEARCH_CONVERSATIONS = "search_conversations"


@dataclass(frozen=True)
class FoundTurn:
    time: str
    user: str
    assistant: str


def _shortened_result(content: str) -> str:
    """Keeps every link of a search, because the user may ask for one of them later."""
    short = shorten(content, _STORED_RESULT_CHARACTERS)
    if short == content or not content.startswith("{"):
        return short
    kept = links_in_json(short)
    missing = [link for link in links_in_json(content) if link not in kept]
    return "\n".join([short, *(f'"href": {json.dumps(link, ensure_ascii=False)}' for link in missing)])


class ConversationStore:
    """
    Complete turns are stored under "messages". They are the history given to the model, without failed tool calls.
    Failed turns are stored under "failed_messages", for people to examine. They never become history,
    so history never ends in an unanswered tool call.
    A line with "new_conversation" hides everything before it from the model. Nothing is deleted.
    """

    def __init__(self, directory: Path):
        self._directory = directory

    async def recent_turns(self, session_id: str, limit: int) -> list[list[dict]]:
        return await asyncio.to_thread(self._read, self._path(session_id), limit)

    async def all_turns(self, limit: int) -> list[dict]:
        """The latest turns of every session as stored, newest first, each with its ``conversation``."""
        return await asyncio.to_thread(self._read_all, limit)

    async def search(
        self, words: Sequence[str], first: Optional[date], last: Optional[date], limit: int, mask: Callable[[str], str] = str,
    ) -> tuple[int, list[FoundTurn]]:
        """
        How many complete turns of any session fit, and the best of them: those with the most of the ``words``, then the
        newest. The newest of all is always among them, because it may correct the others. The words must be in lower
        case. Without words every turn of the period fits, newest first.
        """
        return await asyncio.to_thread(self._search, words, first, last, limit, mask)

    async def append(self, session_id: str, messages: list[dict], source: str = "", steps: Sequence[dict] = ()) -> None:
        await self._append(session_id, {"messages": messages}, source, steps)

    async def append_failed(self, session_id: str, messages: list[dict], source: str, steps: Sequence[dict]) -> None:
        await self._append(session_id, {"failed_messages": messages}, source, steps)

    async def _append(self, session_id: str, turn: dict, source: str, steps: Sequence[dict]) -> None:
        [(key, messages)] = turn.items()
        stored = [
            {**message, "content": _shortened_result(message["content"])}
            if message["role"] == "tool" else message
            for message in messages
        ]
        line = json.dumps(
            {"time": datetime.now().isoformat(timespec="seconds"), "source": source, key: stored, "steps": list(steps)},
            ensure_ascii=False,
        )
        await asyncio.to_thread(self._write_line, self._path(session_id), line)

    async def start_over(self, session_id: str) -> None:
        """The next turn starts without history. A mark in the file, so it also holds after a restart."""
        line = json.dumps({"time": datetime.now().isoformat(timespec="seconds"), _NEW_CONVERSATION: True})
        await asyncio.to_thread(self._write_line, self._path(session_id), line)

    def _path(self, session_id: str) -> Path:
        # Session ids come from API callers, so they never become part of a path.
        return self._directory / f"{hashlib.sha256(session_id.encode('utf-8')).hexdigest()[:32]}.jsonl"

    @classmethod
    def _read(cls, path: Path, limit: int) -> list[list[dict]]:
        if not path.exists():
            return []
        turns: deque[dict] = deque(maxlen=limit)
        for turn in cls._read_lines(path):
            if _NEW_CONVERSATION in turn:
                turns.clear()
            elif "messages" in turn:
                turns.append(turn)
        return [without_failed_calls(turn) for turn in turns]

    def _read_all(self, limit: int) -> list[dict]:
        turns = [
            {**turn, "conversation": path.stem[:8]}
            for path in self._directory.glob("*.jsonl")
            for turn in deque((turn for turn in self._read_lines(path) if _NEW_CONVERSATION not in turn), maxlen=limit)
        ]
        # Reversed first, so that turns of the same second also end up newest first
        return sorted(reversed(turns), key=lambda turn: turn.get("time", ""), reverse=True)[:limit]

    def _search(self, words, first, last, limit, mask) -> tuple[int, list[FoundTurn]]:
        # Reading everything takes 0.2 seconds for 18,000 turns (measured), so there is no index to keep up to date
        ranked = []
        for path in self._directory.glob("*.jsonl"):
            for turn in self._read_lines(path):
                day = turn.get("time", "")[:10]
                if "messages" not in turn or (first and day < first.isoformat()) or (last and day > last.isoformat()):
                    continue
                found = FoundTurn(turn.get("time", ""), _said_by("user", turn), _said_by("assistant", turn))
                if words and not _count(words, found):
                    continue
                # Masked before it is counted again, so that a search cannot tell whether a guessed credential is right
                found = FoundTurn(found.time, mask(found.user), mask(found.assistant))
                count = _count(words, found)
                if words and not count:
                    continue
                # A turn that was itself a look-up repeats the question, and would hide what was asked for
                is_look_up = bool(words) and any(
                    call["function"]["name"] == SEARCH_CONVERSATIONS
                    for message in turn["messages"] for call in message.get("tool_calls") or []
                )
                ranked.append(((not is_look_up, count, found.time), found))
        ranked.sort(key=lambda entry: entry[0], reverse=True)
        best = [found for _, found in ranked[:limit]]
        if ranked:
            newest = max((found for _, found in ranked), key=lambda found: found.time)
            if newest not in best:
                best[-1] = newest
        return len(ranked), best

    @staticmethod
    def _read_lines(path: Path) -> Iterator[dict]:
        with path.open(encoding="utf-8") as file:
            for number, line in enumerate(file, start=1):
                try:
                    turn = json.loads(line)
                except json.JSONDecodeError:
                    turn = None
                if isinstance(turn, dict) and not turn.keys().isdisjoint(("messages", "failed_messages", _NEW_CONVERSATION)):
                    yield turn
                else:
                    logger.warning("[Conversations] Skipping unreadable line %d of %s", number, path.name)

    @staticmethod
    def _write_line(path: Path, line: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # A crash can leave a partial last line. Start on a fresh one so it cannot swallow this turn.
        needs_newline = False
        if path.exists() and path.stat().st_size:
            with path.open("rb") as file:
                file.seek(-1, 2)
                needs_newline = file.read(1) != b"\n"
        with path.open("a", encoding="utf-8", newline="\n") as file:
            file.write(("\n" if needs_newline else "") + line + "\n")


def _said_by(role: str, turn: dict) -> str:
    return "\n".join(message["content"] for message in turn["messages"] if message["role"] == role and message.get("content"))


def _count(words: Sequence[str], turn: FoundTurn) -> int:
    text = f"{turn.user}\n{turn.assistant}".casefold()
    return sum(word in text for word in words)
