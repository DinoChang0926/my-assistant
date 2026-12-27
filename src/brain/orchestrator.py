import asyncio
import logging
from datetime import datetime
from typing import Optional

from src.brain.agent_loop import AgentLoop, TurnRecord, describe_executed
from src.core.events import AgentEvent, AgentResponse
from src.core.interfaces import ChatModelError, RouteConfig, StatusCallback, ToolContext
from src.memory.conversations import ConversationStore
from src.memory.long_term import LongTermMemory
from src.memory.review import ConversationReview
from src.memory.redaction import Mask, mask_messages, withhold_possible_secrets
from src.tools.toolbox import OpenToolbox, Toolbox

logger = logging.getLogger(__name__)

_WEEKDAYS = "一二三四五六日"
_TURNS_REVIEWED = 50


class TaskOrchestrator:
    """Runs one turn: gather tools and memory, run the agent loop, store the outcome."""

    def __init__(
        self,
        loop: AgentLoop,
        toolbox: Toolbox,
        conversations: ConversationStore,
        memory: LongTermMemory,
        max_turns: int,
        turn_timeout_seconds: float,
        mask: Mask = str,
        review: Optional[ConversationReview] = None,
    ):
        self._loop = loop
        self._toolbox = toolbox
        self._conversations = conversations
        self._memory = memory
        self._max_turns = max_turns
        self._turn_timeout_seconds = turn_timeout_seconds
        self._mask = mask
        self._review = review

    async def execute(
        self, event: AgentEvent, route_config: RouteConfig, status_callback: Optional[StatusCallback] = None
    ) -> AgentResponse:
        record = TurnRecord()
        event = event.model_copy(update={"content": self._mask(event.content)})
        try:
            async with asyncio.timeout(self._turn_timeout_seconds):
                await self._run_turn(event, route_config, status_callback, record)
        except TimeoutError:
            logger.warning("[Orchestrator] Turn %s timed out", event.event_id)
            return await self._explain_failure(event, "處理時間過長，這次沒有完成。請再試一次，或把要求拆小一點。", record)
        except ChatModelError as error:
            # The error quotes the answer of the server, which may repeat the conversation
            logger.error("[Orchestrator] Turn %s failed: %s", event.event_id, type(error.__cause__ or error).__name__)
            return await self._explain_failure(event, f"模型這次沒有成功回覆：{error}", record)
        except Exception as error:
            await self._store_failure(event, record, f"發生未預期的錯誤：{type(error).__name__}: {error}")
            raise

        # A tool may have found a value that was written down before it was stored as a credential
        stored = mask_messages(record.messages, self._mask)
        await self._conversations.append(event.session_id, stored, event.source.value, record.steps)
        await self._memory.record_event(event.session_id, stored[0]["content"], stored[-1]["content"])
        return AgentResponse(content=stored[-1]["content"], tool_calls=record.executed, metadata={"session_id": event.session_id})

    async def start_over(self, session_id: str, status_callback: Optional[StatusCallback] = None) -> None:
        """With a ``status_callback`` the user is asked later what of the closed conversation to remember for good."""
        turns = await self._conversations.recent_turns(session_id, _TURNS_REVIEWED)
        await self._conversations.start_over(session_id)
        if self._review and status_callback:
            self._review.start([mask_messages(turn, self._mask) for turn in turns], session_id, status_callback)

    async def _run_turn(
        self,
        event: AgentEvent,
        route_config: RouteConfig,
        status_callback: Optional[StatusCallback],
        record: TurnRecord,
    ) -> None:
        role = route_config.role
        toolbox = await self._toolbox.open(ToolContext(event.session_id, role, status_callback))
        memory = await self._memory.describe(event.session_id)
        turns = await self._conversations.recent_turns(event.session_id, self._max_turns)
        # Everything is masked before it is shortened, because half of a value would not be recognised
        history = [mask_messages(turn, self._mask) for turn in turns]
        await self._loop.run(
            system_prompt=_build_system_prompt(role.system_prompt, memory, toolbox),
            history=history,
            user_text=event.content,
            toolbox=toolbox,
            temperature=role.temperature,
            record=record,
        )

    async def _explain_failure(self, event: AgentEvent, message: str, record: TurnRecord) -> AgentResponse:
        """An explicit memo request is still honoured without the model."""
        await self._store_failure(event, record, message)
        memo_confirmation = await self._memory.save_memo_from(event.content)
        if record.executed:
            message += f"\n\n中斷之前的動作仍然有效，重試前請先確認，以免重複。{describe_executed(record.executed)}"
        return AgentResponse(
            content=memo_confirmation or message,
            tool_calls=record.executed,
            metadata={"session_id": event.session_id, "failed": True},
        )

    async def _store_failure(self, event: AgentEvent, record: TurnRecord, reason: str) -> None:
        """Kept for examination only. The model never sees a failed turn again."""
        messages = record.messages or [{"role": "user", "content": event.content}]
        try:
            stored = withhold_possible_secrets(mask_messages([*messages, {"role": "assistant", "content": reason}], self._mask))
            await self._conversations.append_failed(event.session_id, stored, event.source.value, record.steps)
        except Exception as error:
            # The user must still learn why the turn failed
            logger.error("[Orchestrator] Failed turn %s was not stored: %s", event.event_id, type(error).__name__)


def _build_system_prompt(role_prompt: str, memory: str, toolbox: OpenToolbox) -> str:
    now = datetime.now()
    parts = [
        role_prompt,
        f"現在時間：{now:%Y-%m-%d %H:%M}（星期{_WEEKDAYS[now.weekday()]}）",
    ]
    if memory:
        parts.append(memory)
    if toolbox.unavailable:
        parts.append("注意：外部工具服務目前連不上，搜尋網頁、提醒、行事曆等工具這一輪不能使用。需要它們時請照實告知。")
    return "\n\n".join(parts)
