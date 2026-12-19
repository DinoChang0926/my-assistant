"""Keeps the log of this run in memory, so the inspector page can show it without reading a large file."""
import itertools
import json
import logging
from collections import deque
from datetime import datetime
from typing import Iterable, Optional
from urllib.parse import quote

from src.utils.text import shorten

_MASK = "[已遮蔽]"
_MESSAGE_CHARACTERS = 4000


def _spellings(secret: str) -> set[str]:
    """The secret as it is, and as it looks inside a URL, JSON or a repr."""
    return {secret, quote(secret), quote(secret, safe=""), json.dumps(secret)[1:-1], repr(secret)[1:-1]}


class RecentLogs(logging.Handler):
    def __init__(self, capacity: int = 5000, secrets: Iterable[Optional[str]] = ()):
        super().__init__()
        # Only the message and a traceback. Without a formatter basicConfig would add its own, with time and level
        self.setFormatter(logging.Formatter())
        self.started = datetime.now().isoformat()
        spellings = {spelling for secret in secrets if secret for spelling in _spellings(secret)}
        # Longest first, so that a shorter one cannot leave the rest of a longer one behind
        self._secrets = sorted(spellings, key=len, reverse=True)
        self._entries: deque[dict] = deque(maxlen=capacity)
        self._numbers = itertools.count(1)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
            for secret in self._secrets:
                message = message.replace(secret, _MASK)
            self._entries.append({
                "number": next(self._numbers),
                "time": datetime.fromtimestamp(record.created).isoformat(timespec="milliseconds"),
                "level": record.levelname,
                "logger": record.name,
                "message": shorten(message, _MESSAGE_CHARACTERS),
            })
        except Exception:
            self.handleError(record)

    def entries(self, after: int = 0) -> list[dict]:
        """Oldest first. ``after`` is the number of the last entry the caller already has."""
        with self.lock:
            return [entry for entry in self._entries if entry["number"] > after]
