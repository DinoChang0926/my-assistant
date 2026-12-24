"""Facts and recent events shared by every conversation.

The files are also written by the MCP tools in ``my-tools/``, so their format is shared:
``local_memory.json`` is an object, ``event_log.json`` is a list of entries.
"""
import asyncio
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

from src.utils.json_store import read_json, update_json

logger = logging.getLogger(__name__)

_FACTS_SHOWN = 10
_KEY_CHARACTERS = 60
_FACT_CHARACTERS = 60
_EVENTS_SHOWN = 2
_EVENT_CHARACTERS = 80
_EVENTS_KEPT = 50
_EVENT_LIFETIME = timedelta(days=7)
_REMINDER_PREFIX = "reminder_"
_MEMO_TRIGGERS = ("寫一筆新的備忘錄", "新增備忘錄")


class LongTermMemory:
    def __init__(self, storage_path: Path, mask: Callable[[str], str] = str):
        self._mask = mask
        self._facts_file = storage_path / "local_memory.json"
        self._events_file = storage_path / "event_log.json"

    async def describe(self, session_id: str) -> str:
        """Short summary for the system prompt. Empty when nothing is stored."""
        return await asyncio.to_thread(self._describe, session_id)

    async def record_event(self, session_id: str, user_text: str, reply: str) -> None:
        """Remember what this turn was about. A failure here must not cost the user their answer."""
        entry = {
            "timestamp": datetime.now().isoformat(),
            "key": "conversation",
            "value": f"使用者：{_clip(user_text, 100)}｜助理：{_clip(reply, 100)}",
            "session_id": session_id,
        }
        try:
            await asyncio.to_thread(self._add_event, entry)
        except (OSError, ValueError) as error:
            logger.error("[Memory] Event not recorded: %s: %s", type(error).__name__, error)

    async def save_memo_from(self, text: str) -> Optional[str]:
        """Store an explicit memo request without the model. Returns a confirmation, or None if it is not one."""
        memo = _extract_memo(text)
        if memo is None:
            return None
        key = f"memo_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        try:
            await asyncio.to_thread(self._add_fact, key, memo)
        except (OSError, ValueError) as error:
            logger.error("[Memory] Memo not saved: %s: %s", type(error).__name__, error)
            return None
        return f"已寫入新的備忘錄（{key}）：{memo}"

    def _describe(self, session_id: str) -> str:
        lines = []
        # Reminders share the file. They have their own tool and would push the facts out of the list.
        facts = {key: value for key, value in self._read_for_prompt(self._facts_file, {}).items()
                 if not key.startswith(_REMINDER_PREFIX)}
        for key, value in list(facts.items())[-_FACTS_SHOWN:]:
            lines.append(f"- {self._shown(key, _KEY_CHARACTERS)}：{self._shown(value, _FACT_CHARACTERS)}")
        if len(facts) > _FACTS_SHOWN:
            lines.append(f"- 另有 {len(facts) - _FACTS_SHOWN} 筆較早的記憶，可用 local_memory 的 list 查詢")
        # This session's own turns are already in its history.
        others = [entry for entry in self._read_for_prompt(self._events_file, [])
                  if isinstance(entry, dict) and entry.get("session_id") != session_id]
        for entry in others[-_EVENTS_SHOWN:]:
            date = str(entry.get("timestamp", ""))[:10]
            lines.append(f"- [{date}] {self._shown(entry.get('key'), _KEY_CHARACTERS)}：{self._shown(entry.get('value', ''), _EVENT_CHARACTERS)}")
        return "\n".join(lines)

    def _shown(self, value: Any, limit: int) -> str:
        return _clip(self._mask(str(value)), limit)

    def _add_event(self, entry: dict) -> None:
        oldest = (datetime.now() - _EVENT_LIFETIME).isoformat()
        with update_json(self._events_file, []) as entries:
            recent = [old for old in entries if str(old.get("timestamp", "")) >= oldest]
            entries[:] = [*recent, entry][-_EVENTS_KEPT:]

    def _add_fact(self, key: str, value: str) -> None:
        with update_json(self._facts_file, {}) as facts:
            facts[key] = value

    @staticmethod
    def _read_for_prompt(path: Path, empty: Any) -> Any:
        try:
            return read_json(path, empty)
        except (OSError, ValueError) as error:
            logger.error("[Memory] Cannot read %s: %s: %s", path.name, type(error).__name__, error)
            return empty


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit] + "…"


def _extract_memo(text: str) -> Optional[str]:
    for trigger in _MEMO_TRIGGERS:
        for colon in ("：", ":"):
            _, found, memo = text.partition(trigger + colon)
            if found and memo.strip():
                return memo.strip()
    return None
