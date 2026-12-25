import logging
import time
from dataclasses import replace

from src.core.interfaces import ChatModel, ChatModelError, ChatReply, ToolSpec

logger = logging.getLogger(__name__)


class FallbackChatModel(ChatModel):
    """Asks the backup when the preferred model fails, for example because its usage limit is reached."""

    def __init__(self, preferred: ChatModel, backup: ChatModel, pause_seconds: float = 300.0):
        """After a failure the preferred model is left alone for a while, so that not every message has to wait for it.

        Its errors must not quote the conversation: the reason is logged and stored with every conversation of that time.
        """
        self._preferred = preferred
        self._backup = backup
        self._pause_seconds = pause_seconds
        self._paused_until = 0.0
        self._reason = ""

    async def complete(self, messages: list[dict], tools: list[ToolSpec], temperature: float) -> ChatReply:
        if time.monotonic() >= self._paused_until:
            try:
                return await self._preferred.complete(messages, tools, temperature)
            except ChatModelError as error:
                self._paused_until = time.monotonic() + self._pause_seconds
                self._reason = str(error)
                logger.warning("[Model] Using the backup for %.0f seconds: %s", self._pause_seconds, error)
        reason = self._reason
        try:
            return replace(await self._backup.complete(messages, tools, temperature), instead_of=reason)
        except ChatModelError as error:
            error.instead_of = reason
            raise

    async def close(self) -> None:
        try:
            await self._preferred.close()
        finally:
            await self._backup.close()
