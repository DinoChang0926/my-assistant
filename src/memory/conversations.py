"""Conversation history on disk: one JSON Lines file per session, one line per finished turn."""
import asyncio
import hashlib
import json
import logging
from collections import deque
from datetime import datetime
from pathlib import Path

from src.utils.text import shorten

logger = logging.getLogger(__name__)

_STORED_RESULT_CHARACTERS = 500


class ConversationStore:
    """Only complete turns are written, so stored history never ends in an unanswered tool call."""

    def __init__(self, directory: Path):
        self._directory = directory

    async def recent_turns(self, session_id: str, limit: int) -> list[list[dict]]:
        return await asyncio.to_thread(self._read, self._path(session_id), limit)

    async def append(self, session_id: str, messages: list[dict]) -> None:
        stored = [
            {**message, "content": shorten(message["content"], _STORED_RESULT_CHARACTERS)}
            if message["role"] == "tool" else message
            for message in messages
        ]
        line = json.dumps({"time": datetime.now().isoformat(timespec="seconds"), "messages": stored}, ensure_ascii=False)
        await asyncio.to_thread(self._write_line, self._path(session_id), line)

    def _path(self, session_id: str) -> Path:
        # Session ids come from API callers, so they never become part of a path.
        return self._directory / f"{hashlib.sha256(session_id.encode('utf-8')).hexdigest()[:32]}.jsonl"

    @staticmethod
    def _read(path: Path, limit: int) -> list[list[dict]]:
        if not path.exists():
            return []
        turns: deque[list[dict]] = deque(maxlen=limit)
        with path.open(encoding="utf-8") as file:
            for number, line in enumerate(file, start=1):
                try:
                    turns.append(json.loads(line)["messages"])
                except (json.JSONDecodeError, KeyError, TypeError):
                    logger.warning("[Conversations] Skipping unreadable line %d of %s", number, path.name)
        return list(turns)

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
