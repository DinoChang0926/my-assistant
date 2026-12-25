"""Conversation history on disk: one JSON Lines file per session, one line per turn."""
import asyncio
import hashlib
import json
import logging
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Iterator, Sequence

from src.memory.turns import without_failed_calls
from src.utils.text import links_in_json, shorten

logger = logging.getLogger(__name__)

_STORED_RESULT_CHARACTERS = 500
_NEW_CONVERSATION = "new_conversation"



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
