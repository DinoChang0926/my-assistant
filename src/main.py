import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

import uvicorn
from fastapi import FastAPI

from src.brain.agent_loop import AgentLoop
from src.brain.orchestrator import TaskOrchestrator
from src.brain.router import IntentClassifier
from src.config import settings
from src.core.interfaces import ChatModel, CodingAgent, StatusCallback
from src.evolution.approvals import Questions
from src.evolution.assignments import INSTRUCTIONS
from src.evolution.publisher import ToolPublisher
from src.evolution.sandbox import Sandbox
from src.evolution.store import ToolStore
from src.evolution.workshop import Workshop
from src.llm.agent_chat_model import AgentChatModel
from src.llm.claude_cli import ClaudeCli
from src.llm.fallback import FallbackChatModel
from src.llm.openai_compatible import OpenAICompatibleChatModel
from src.memory.conversations import ConversationStore
from src.memory.facts import FactStore
from src.memory.keeper import MemoryKeeper
from src.memory.long_term import LongTermMemory
from src.memory.review import ConversationReview
from src.perception import rest_api
from src.perception.gateway import UnifiedGateway
from src.perception.scheduler import SchedulerService
from src.perception.telegram_bot import TelegramBot
from src.tools.conversation_source import ConversationToolSource
from src.tools.credential_source import CredentialToolSource
from src.tools.mcp_process import McpServerProcess
from src.tools.mcp_source import McpToolSource
from src.tools.memory_source import MemoryToolSource
from src.tools.page_source import PageToolSource
from src.tools.registry import ToolRegistry
from src.tools.self_made_source import SelfMadeToolSource
from src.tools.toolbox import Toolbox
from src.utils.credentials import CredentialStore
from src.utils.recent_logs import MaskedFormatter, RecentLogs

MCP_BASE_URL = "http://127.0.0.1:8001"

os.makedirs(settings.SESSION_STORAGE_PATH, exist_ok=True)
credentials = CredentialStore(Path(settings.SESSION_STORAGE_PATH), settings.CREDENTIAL_PASSWORD)
recent_logs = RecentLogs(mask=credentials.mask, secrets=(
    settings.TELEGRAM_BOT_TOKEN, settings.LLM_API_KEY, settings.CLAUDE_CODE_OAUTH_TOKEN, settings.ANTHROPIC_API_KEY,
    settings.CREDENTIAL_PASSWORD,
))
log_handlers = [
    logging.FileHandler(os.path.join(settings.SESSION_STORAGE_PATH, "debug.log"), encoding="utf-8", mode="a"),
    logging.StreamHandler(sys.stdout),
]
for log_handler in log_handlers:
    log_handler.setFormatter(MaskedFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", credentials.mask))
logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
    handlers=[*log_handlers, recent_logs],
)
# httpx logs every request URL, and Telegram puts the bot token in the URL.
for noisy_logger in ("httpcore", "httpx", "mcp"):
    logging.getLogger(noisy_logger).setLevel(logging.WARNING)

# At DEBUG it writes every message it sends to the log
logging.getLogger("telegram").setLevel(logging.INFO)

logger = logging.getLogger("src.main")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # uvicorn keeps its messages from the root logger, and errors in a request are among them
    logging.getLogger("uvicorn").addHandler(recent_logs)
    storage_path = Path(settings.SESSION_STORAGE_PATH)
    model = _chat_model(storage_path)

    registry = ToolRegistry()
    await registry.refresh()
    conversations = ConversationStore(storage_path / "conversations")
    keeper = MemoryKeeper(FactStore(storage_path), Questions(storage_path / "memory_questions.json"), credentials.mask)
    sources = [
        registry, ConversationToolSource(conversations, credentials.mask), MemoryToolSource(keeper), CredentialToolSource(credentials),
        PageToolSource(
            McpToolSource(f"{MCP_BASE_URL}/sse"), model,
            settings.LLM_CONTEXT_TOKENS - settings.LLM_MAX_REPLY_TOKENS, credentials.mask,
        ),
    ]
    workshop = tool_store = publisher = None
    if settings.self_made_tools_enabled:
        tool_store = ToolStore(storage_path / "self_made_tools")
        sandbox = Sandbox(settings.SANDBOX_SOCKET)
        questions = Questions(storage_path / "self_made_tools" / "questions.json")
        if settings.TOOLS_REPO:
            publisher = ToolPublisher(tool_store, storage_path / "self_made_tools" / "published.json", settings.TOOLS_REPO, credentials)
        workshop = Workshop(
            _coding_agent(storage_path), sandbox, tool_store, questions, other_tools=Toolbox(list(sources)), mask=credentials.mask,
            **({"on_change": publisher.start} if publisher else {}),
        )
        # Last, so a self-made tool can never take the place of another one
        sources.append(SelfMadeToolSource(tool_store, sandbox, workshop, credentials.readable))
    toolbox = Toolbox(sources, credentials.mask)
    memory = LongTermMemory(storage_path, credentials.mask)
    # About one token for each Chinese character, so half of the context is left for the rest
    review = ConversationReview(model, memory, keeper, characters=settings.LLM_CONTEXT_TOKENS // 2)

    orchestrator = TaskOrchestrator(
        loop=AgentLoop(model, settings.LLM_CONTEXT_TOKENS, settings.LLM_MAX_REPLY_TOKENS),
        toolbox=toolbox,
        conversations=conversations,
        memory=memory,
        max_turns=settings.SESSION_MAX_TURNS,
        turn_timeout_seconds=settings.TURN_TIMEOUT_SECONDS,
        mask=credentials.mask,
        review=review,
    )
    gateway = UnifiedGateway(IntentClassifier(), orchestrator)
    rest_api.set_dependencies(gateway, registry, toolbox, conversations, recent_logs, workshop, tool_store)

    mcp_server = McpServerProcess(MCP_BASE_URL, settings.SESSION_STORAGE_PATH)
    telegram_bot = None
    scheduler = None
    try:
        await mcp_server.start()
        if settings.TELEGRAM_BOT_TOKEN:
            telegram_bot, scheduler = await _start_telegram(gateway, workshop, keeper)
        # If Telegram is down now, the user is told after the next start
        if workshop and (telegram_bot or not settings.TELEGRAM_BOT_TOKEN):
            await workshop.report_interrupted(telegram_bot.notifier if telegram_bot else lambda session_id: None)
        if publisher:
            # What could not be sent earlier
            publisher.start(_tell_everybody(telegram_bot) if telegram_bot else None)
        logger.info("Startup complete")
        yield
    finally:
        logger.info("Shutting down")
        for component_name, stop in (
            # First, so it can still tell the user that it was interrupted
            ("workshop", workshop and workshop.stop),
            ("publisher", publisher and publisher.stop),
            ("review", review.stop),
            ("scheduler", scheduler and scheduler.stop),
            ("telegram", telegram_bot and telegram_bot.stop),
            ("mcp", mcp_server.stop),
            ("model", model.close),
        ):
            if not stop:
                continue
            try:
                await stop()
            except Exception:
                logger.exception("Error stopping %s", component_name)


def _tell_everybody(telegram_bot: TelegramBot) -> StatusCallback:
    """For what happens at the start, which belongs to no conversation."""
    async def notify(message: str) -> None:
        for user_id in settings.telegram_allowed_users:
            await telegram_bot.notifier(f"telegram_{user_id}")(message)

    return notify


def _chat_model(storage_path: Path) -> ChatModel:
    local = OpenAICompatibleChatModel(
        base_url=settings.LLM_BASE_URL,
        model=settings.LLM_MODEL,
        api_key=settings.LLM_API_KEY,
        max_reply_tokens=settings.LLM_MAX_REPLY_TOKENS,
        reasoning_effort=settings.LLM_REASONING_EFFORT,
    )
    logger.info("Model backend: %s at %s", settings.LLM_MODEL, settings.LLM_BASE_URL)
    if not settings.CHAT_AGENT:
        return local
    if settings.CHAT_AGENT != "claude":
        raise ValueError("CHAT_AGENT in .env is unknown. Supported: claude")
    if not _claude_credentials(storage_path):
        logger.warning("CHAT_AGENT is set, but .env has no sign-in for it. It only works if Claude is signed in on this computer.")

    def agent_with(instructions: str) -> CodingAgent:
        # The conversation is already stored by the assistant itself
        return ClaudeCli(
            settings.CHAT_AGENT_MODEL, instructions, (storage_path / "chat_agent").resolve(), _claude_credentials(storage_path),
            keeps_conversations=False, timeout_seconds=settings.CHAT_AGENT_TIMEOUT_SECONDS,
        )

    logger.info("Conversations go to %s first, the model above is the backup", settings.CHAT_AGENT_MODEL)
    return FallbackChatModel(AgentChatModel(settings.CHAT_AGENT_MODEL, agent_with), local)


def _coding_agent(storage_path: Path) -> CodingAgent:
    """Together with _chat_model the only place that knows which agents exist."""
    if settings.CODING_AGENT == "claude":
        return ClaudeCli(
            settings.CODING_AGENT_MODEL, INSTRUCTIONS, (storage_path / "coding_agent").resolve(), _claude_credentials(storage_path),
            timeout_seconds=settings.CODING_AGENT_TIMEOUT_SECONDS,
        )
    raise ValueError("Self-made tools need CODING_AGENT in .env. Supported: claude")


def _claude_credentials(storage_path: Path) -> dict[str, str]:
    # According to its documentation Claude itself would prefer the key, which is billed separately
    if settings.CLAUDE_CODE_OAUTH_TOKEN:
        credentials = {"CLAUDE_CODE_OAUTH_TOKEN": settings.CLAUDE_CODE_OAUTH_TOKEN}
    elif settings.ANTHROPIC_API_KEY:
        credentials = {"ANTHROPIC_API_KEY": settings.ANTHROPIC_API_KEY}
    else:
        credentials = {}
    if credentials:
        # Its conversations have to outlive the container. [推論] Without credentials it needs its usual folder for the sign-in
        credentials["CLAUDE_CONFIG_DIR"] = str((storage_path / "claude").resolve())
    return credentials


async def _start_telegram(gateway: UnifiedGateway, workshop: Optional[Workshop], keeper: MemoryKeeper):
    """A bad token or a network problem must not take the REST API down with it."""
    try:
        bot = TelegramBot(gateway, workshop, keeper)
        await bot.start_bot()
        scheduler = SchedulerService(bot)
        await scheduler.start()
        return bot, scheduler
    except Exception as error:
        # A rejected token is quoted in the message, so only the type is logged
        logger.error("Telegram failed to start (%s). The REST API stays available.", type(error).__name__)
        return None, None


rest_api.app.router.lifespan_context = lifespan
app = rest_api.app

if __name__ == "__main__":
    uvicorn.run(app, host=settings.API_HOST, port=settings.API_PORT, log_level=settings.LOG_LEVEL.lower())
