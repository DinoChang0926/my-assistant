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
from src.utils.text import shorten

logger = logging.getLogger(__name__)

_STORED_RESULT_CHARACTERS = 500


class ConversationStore:
    """
    Complete turns are stored under "messages". They are the history given to the model, without failed tool calls.
    Failed turns are stored under "failed_messages", for people to examine. They never become history,
    so history never ends in an unanswered tool call.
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
            {**message, "content": shorten(message["content"], _STORED_RESULT_CHARACTERS)}
            if message["role"] == "tool" else message
            for message in messages
        ]
        line = json.dumps(
            {"time": datetime.now().isoformat(timespec="seconds"), "source": source, key: stored, "steps": list(steps)},
            ensure_ascii=False,
        )
        await asyncio.to_thread(self._write_line, self._path(session_id), line)

    def _path(self, session_id: str) -> Path:
        # Session ids come from API callers, so they never become part of a path.
        return self._directory / f"{hashlib.sha256(session_id.encode('utf-8')).hexdigest()[:32]}.jsonl"

    @classmethod
    def _read(cls, path: Path, limit: int) -> list[list[dict]]:
        if not path.exists():
            return []
        turns = deque((turn for turn in cls._read_lines(path) if "messages" in turn), maxlen=limit)
        return [without_failed_calls(turn) for turn in turns]

    def _read_all(self, limit: int) -> list[dict]:
        turns = [
            {**turn, "conversation": path.stem[:8]}
            for path in self._directory.glob("*.jsonl")
            for turn in deque(self._read_lines(path), maxlen=limit)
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
                if isinstance(turn, dict) and ("messages" in turn or "failed_messages" in turn):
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
