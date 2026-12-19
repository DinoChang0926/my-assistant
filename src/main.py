import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from src.brain.agent_loop import AgentLoop
from src.brain.orchestrator import TaskOrchestrator
from src.brain.router import IntentClassifier
from src.config import settings
from src.llm.openai_compatible import OpenAICompatibleChatModel
from src.memory.conversations import ConversationStore
from src.memory.long_term import LongTermMemory
from src.perception import rest_api
from src.perception.gateway import UnifiedGateway
from src.perception.scheduler import SchedulerService
from src.perception.telegram_bot import TelegramBot
from src.tools.mcp_process import McpServerProcess
from src.tools.mcp_source import McpToolSource
from src.tools.registry import ToolRegistry
from src.tools.toolbox import Toolbox
from src.utils.recent_logs import RecentLogs

MCP_BASE_URL = "http://127.0.0.1:8001"

os.makedirs(settings.SESSION_STORAGE_PATH, exist_ok=True)
recent_logs = RecentLogs(secrets=(settings.TELEGRAM_BOT_TOKEN, settings.LLM_API_KEY))
logging.basicConfig(
    level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(os.path.join(settings.SESSION_STORAGE_PATH, "debug.log"), encoding="utf-8", mode="a"),
        logging.StreamHandler(sys.stdout),
        recent_logs,
    ],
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
    model = OpenAICompatibleChatModel(
        base_url=settings.LLM_BASE_URL,
        model=settings.LLM_MODEL,
        api_key=settings.LLM_API_KEY,
        max_reply_tokens=settings.LLM_MAX_REPLY_TOKENS,
        reasoning_effort=settings.LLM_REASONING_EFFORT,
    )
    logger.info("Model backend: %s at %s", settings.LLM_MODEL, settings.LLM_BASE_URL)

    registry = ToolRegistry()
    await registry.refresh()
    toolbox = Toolbox([registry, McpToolSource(f"{MCP_BASE_URL}/sse")])

    conversations = ConversationStore(storage_path / "conversations")
    orchestrator = TaskOrchestrator(
        loop=AgentLoop(model, settings.LLM_CONTEXT_TOKENS, settings.LLM_MAX_REPLY_TOKENS),
        toolbox=toolbox,
        conversations=conversations,
        memory=LongTermMemory(storage_path),
        max_turns=settings.SESSION_MAX_TURNS,
        turn_timeout_seconds=settings.TURN_TIMEOUT_SECONDS,
    )
    gateway = UnifiedGateway(IntentClassifier(), orchestrator)
    rest_api.set_dependencies(gateway, registry, toolbox, conversations, recent_logs)

    mcp_server = McpServerProcess(MCP_BASE_URL, settings.SESSION_STORAGE_PATH)
    telegram_bot = None
    scheduler = None
    try:
        await mcp_server.start()
        if settings.TELEGRAM_BOT_TOKEN:
            telegram_bot, scheduler = await _start_telegram(gateway)
        logger.info("Startup complete")
        yield
    finally:
        logger.info("Shutting down")
        for component_name, stop in (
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


async def _start_telegram(gateway: UnifiedGateway):
    """A bad token or a network problem must not take the REST API down with it."""
    try:
        bot = TelegramBot(gateway)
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
