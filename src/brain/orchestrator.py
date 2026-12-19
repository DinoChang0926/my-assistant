import asyncio
import logging
from datetime import datetime
from typing import Optional

from src.brain.agent_loop import AgentLoop, LoopResult, describe_executed
from src.core.events import AgentEvent, AgentResponse
from src.core.interfaces import ChatModelError, RouteConfig, StatusCallback, ToolContext
from src.memory.conversations import ConversationStore
from src.memory.long_term import LongTermMemory
from src.memory.redaction import redact_secrets
from src.tools.toolbox import OpenToolbox, Toolbox

logger = logging.getLogger(__name__)

_WEEKDAYS = "一二三四五六日"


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
    ):
        self._loop = loop
        self._toolbox = toolbox
        self._conversations = conversations
        self._memory = memory
        self._max_turns = max_turns
        self._turn_timeout_seconds = turn_timeout_seconds

    async def execute(
        self, event: AgentEvent, route_config: RouteConfig, status_callback: Optional[StatusCallback] = None
    ) -> AgentResponse:
        executed: list[dict] = []
        try:
            async with asyncio.timeout(self._turn_timeout_seconds):
                result = await self._run_turn(event, route_config, status_callback, executed)
        except TimeoutError:
            logger.warning("[Orchestrator] Turn %s timed out", event.event_id)
            return await self._explain_failure(event, "處理時間過長，這次沒有完成。請再試一次，或把要求拆小一點。", executed)
        except ChatModelError as error:
            # The error quotes the answer of the server, which may repeat the conversation
            logger.error("[Orchestrator] Turn %s failed: %s", event.event_id, type(error.__cause__ or error).__name__)
            return await self._explain_failure(event, f"模型這次沒有成功回覆：{error}", executed)

        # The prompt forbids repeating passwords, but a small model still does it
        stored = redact_secrets(result.messages)
        await self._conversations.append(event.session_id, stored)
        await self._memory.record_event(event.session_id, stored[0]["content"], stored[-1]["content"])
        return AgentResponse(content=stored[-1]["content"], tool_calls=executed, metadata={"session_id": event.session_id})

    async def _run_turn(
        self,
        event: AgentEvent,
        route_config: RouteConfig,
        status_callback: Optional[StatusCallback],
        executed: list[dict],
    ) -> LoopResult:
        role = route_config.role
        toolbox = await self._toolbox.open(ToolContext(event.session_id, role, status_callback))
        memory = await self._memory.describe(event.session_id)
        history = await self._conversations.recent_turns(event.session_id, self._max_turns)
        return await self._loop.run(
            system_prompt=_build_system_prompt(role.system_prompt, memory, toolbox),
            history=history,
            user_text=event.content,
            toolbox=toolbox,
            temperature=role.temperature,
            executed=executed,
        )

    async def _explain_failure(self, event: AgentEvent, message: str, executed: list[dict]) -> AgentResponse:
        """Failed turns are not stored. An explicit memo request is still honoured without the model."""
        memo_confirmation = await self._memory.save_memo_from(event.content)
        if executed:
            message += f"\n\n中斷之前的動作仍然有效，重試前請先確認，以免重複。{describe_executed(executed)}"
        return AgentResponse(
            content=memo_confirmation or message,
            tool_calls=executed,
            metadata={"session_id": event.session_id, "failed": True},
        )


def _build_system_prompt(role_prompt: str, memory: str, toolbox: OpenToolbox) -> str:
    now = datetime.now()
    parts = [
        role_prompt,
        f"現在時間：{now:%Y-%m-%d %H:%M}（星期{_WEEKDAYS[now.weekday()]}）",
    ]
    if memory:
        parts.append("你已經記得的事（結尾是「…」代表被截短，需要全文時用 local_memory 讀取）：\n" + memory)
    if toolbox.unavailable:
        parts.append("注意：外部工具服務目前連不上，記憶、搜尋、行事曆等工具這一輪不能使用。需要它們時請照實告知。")
    return "\n\n".join(parts)
