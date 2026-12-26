import logging
import asyncio
import uuid
import json
import html
import traceback
from pathlib import Path
from typing import Awaitable, Callable, Optional
from telegram import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.ext import (
    Application, ApplicationBuilder, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes,
    Defaults, MessageHandler, TypeHandler, filters,
)
from src.config import settings
from src.core.events import AgentEvent, InputSource
from src.core.replies import CHOSEN
from src.core.interfaces import StatusCallback
from src.evolution.workshop import Workshop
from src.memory.keeper import ANSWER_KIND, MemoryKeeper
from src.perception.gateway import UnifiedGateway
from src.utils.json_store import locked, replace_file

logger = logging.getLogger(__name__)

_CREDENTIALS_SIZE_LIMIT = 100_000
# Buttons that start with this are handled by the program and never reach the model
_ANSWER_PREFIX = "answer"


def _pressed_label(query: CallbackQuery) -> Optional[str]:
    """The text on the pressed button, or None: Telegram omits the keyboard of very old messages."""
    markup = getattr(query.message, "reply_markup", None)
    for row in markup.inline_keyboard if markup else ():
        for button in row:
            if button.callback_data == query.data:
                return button.text
    return None


class TelegramBot:
    """
    Telegram Bot Interface for the Agent.
    Connects Telegram updates to the UnifiedGateway.
    """
    
    def __init__(self, gateway: UnifiedGateway, workshop: Optional[Workshop] = None, keeper: Optional[MemoryKeeper] = None):
        self.gateway = gateway
        self.workshop = workshop
        self.keeper = keeper
        self.app: Optional[Application] = None
        self.bot_token = settings.TELEGRAM_BOT_TOKEN
        self.allowed_users = settings.telegram_allowed_users

    async def initialize(self):
        """Initialize the bot application."""
        if not self.bot_token:
            return
        logger.info("Initializing Telegram Bot...")
        # Telegram opens an address to show a preview, so a reply could carry data to a stranger without any click
        defaults = Defaults(link_preview_options=LinkPreviewOptions(is_disabled=True))
        self.app = ApplicationBuilder().token(self.bot_token).defaults(defaults).build()
        
        if not self.allowed_users:
            logger.warning("TELEGRAM_ALLOWED_USER_IDS is empty, so the bot refuses everybody")

        # Handlers. The lower group runs first and covers every kind of update.
        self.app.add_handler(TypeHandler(Update, self.refuse_strangers), group=-1)
        self.app.add_handler(CommandHandler('start', self.handle_start))
        self.app.add_handler(CommandHandler('new', self.handle_new))
        if self.keeper is not None:
            self.app.add_handler(CommandHandler('memory', self.handle_memory))
            self.app.add_handler(CommandHandler('forget', self.handle_forget))
        self.app.add_handler(MessageHandler(filters.TEXT & (~filters.COMMAND), self.handle_message))
        self.app.add_handler(MessageHandler(filters.Document.ALL, self.handle_document))
        self.app.add_handler(CallbackQueryHandler(self.handle_callback_query))
        
        await self.app.initialize()

    async def start_bot(self):
        """Start the bot polling."""
        if not self.app:
            await self.initialize()
        
        if self.app:
            logger.info("Starting Telegram Bot polling (Async)...")
            await self.app.start()
            await self.app.updater.start_polling(drop_pending_updates=True)

    async def stop(self):
        """Shutdown the bot."""
        if self.app:
            logger.info("Stopping Telegram Bot...")
            if self.app.updater.running:
                await self.app.updater.stop()
            await self.app.stop()
            await self.app.shutdown()

    def notifier(self, session_id: str) -> Optional[StatusCallback]:
        """To write to the chat of a conversation without an update from it. None for other conversations."""
        chat_id = session_id.removeprefix("telegram_")
        if chat_id == session_id or not chat_id.lstrip("-").isdigit():
            return None
        return lambda message: self._send_message_or_buttons(self.app, int(chat_id), message)

    async def refuse_strangers(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Stop every update that does not come from an allowed user."""
        user = update.effective_user
        if user and user.id in self.allowed_users:
            return
        logger.warning("Refused a Telegram update from user %s", user.id if user else "unknown")
        if user and update.message:
            # Any other exception than the one below would let the update through to the next group
            try:
                await update.message.reply_text(
                    f"這個機器人只提供給指定的使用者。你的使用者編號是 {user.id}，"
                    "如果你是擁有者，請把它填進 TELEGRAM_ALLOWED_USER_IDS 後重新啟動。"
                )
            except Exception as error:
                logger.warning("Could not answer a refused user: %s", type(error).__name__)
        raise ApplicationHandlerStop

    async def handle_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        logger.info(f"Command /start received from {update.effective_user.id}")
        await update.message.reply_text(
            "您好！我是您的 AI 助理。您可以直接與我對話，我可以搜尋網頁、管理行事曆與提醒，並記住重要的事。"
            "想從空白的對話重新開始時，輸入 /new；想看我記住了什麼時，輸入 /memory。"
        )

    async def handle_new(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.effective_chat.id
        logger.info("Command /new received from %s", chat_id)
        try:
            started = await self.gateway.start_over(
                f"telegram_{chat_id}", lambda message: self._send_message_or_buttons(context, chat_id, message))
        except OSError as error:
            logger.error("Could not start a new conversation: %s", type(error).__name__)
            await context.bot.send_message(chat_id=chat_id, text=f"⚠️ 沒有清空對話（{type(error).__name__}），請再試一次。")
            return
        await context.bot.send_message(chat_id=chat_id, text=(
            "已經重新開始，我不會再看到之前的對話。你要我記住的事、憑證和自製工具都還在。"
            "剛才的對話裡如果有值得長期記住的事，稍後會問你。"
            if started else "⏳ 上一則訊息仍在處理中，對話還沒有清空。請等它回覆後再輸入 /new。"
        ))

    async def handle_memory(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """List the long-term memory. No model is involved."""
        async def show(notify: StatusCallback) -> None:
            for message in await self.keeper.overview():
                await notify(message)

        await self._use_memory(context, update.effective_chat.id, show)

    async def handle_forget(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat_id = update.effective_chat.id
        number = context.args[0] if len(context.args or ()) == 1 else ""

        async def forget(notify: StatusCallback) -> None:
            if number.isdecimal():
                await self.keeper.forget(int(number), f"telegram_{chat_id}", notify)
            else:
                await notify("請在 /forget 後面加上一個編號，例如 /forget 3。編號可以用 /memory 查看。")

        await self._use_memory(context, chat_id, forget)

    async def _use_memory(self, context: ContextTypes.DEFAULT_TYPE, chat_id: int, action: Callable[[StatusCallback], Awaitable[None]]):
        async def notify(message: str) -> None:
            await self._send_message_or_buttons(context, chat_id, message)

        try:
            await action(notify)
        except (OSError, ValueError) as error:
            logger.error("Error using the memory: %s", type(error).__name__)
            await notify(f"⚠️ 記憶目前無法使用（{type(error).__name__}）。")

    async def handle_callback_query(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle Inline Keyboard button clicks."""
        query = update.callback_query
        try:
            await query.answer()  # Acknowledge the button press (removes loading state)
        except Exception as e:
            logger.warning(f"Failed to answer callback query (could be a timeout): {e}")

        chat_id = update.effective_chat.id
        if (query.data or "").startswith(f"{_ANSWER_PREFIX}:"):
            await self._answer_workshop(query, context, chat_id)
            return
        if (query.data or "").startswith(f"{ANSWER_KIND}:") and self.keeper is not None:
            _, code, option = query.data.split(":")

            async def answer(notify: StatusCallback) -> None:
                await notify(await self.keeper.answer(code, int(option), f"telegram_{chat_id}"))

            await self._use_memory(context, chat_id, answer)
            return
        choice = _pressed_label(query)
        session_id = f"telegram_{chat_id}"
        
        logger.info("Received callback query from %s", chat_id)
        if choice is None:
            await context.bot.send_message(chat_id=chat_id, text="這個選單已經失效，請直接輸入你的選擇。")
            return
        
        # Show which button was pressed by editing the original message
        original_text = query.message.text or ""
        safe_original = html.escape(original_text)
        safe_callback = html.escape(choice)
        
        try:
            await query.edit_message_text(
                text=f"{safe_original}\n\n✅ 你選擇了：<b>{safe_callback}</b>",
                parse_mode="HTML",
                reply_markup=None  # Remove the keyboard after selection
            )
        except Exception as e:
            logger.warning(f"Failed to edit message text: {e}")
        
        event = AgentEvent(
            event_id=str(uuid.uuid4()),
            source=InputSource.TELEGRAM,
            session_id=session_id,
            content=f"{CHOSEN}{choice}」",
        )
        
        async def send_status(msg: str):
            await self._send_message_or_buttons(context, chat_id, msg)
        
        try:
            try:
                await context.bot.send_chat_action(chat_id=chat_id, action="typing")
            except Exception as e:
                logger.warning(f"Failed to send typing action: {e}")
            response = await self.gateway.process(event, status_callback=send_status)
            reply_content = response.content if response.content and response.content.strip() else None
            if reply_content:
                await context.bot.send_message(chat_id=chat_id, text=reply_content)
            elif not response.tool_calls:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="⚠️ AI 模型處理按鈕後未回傳任何內容。請再試一次。"
                )
        except Exception as e:
            logger.error("Error processing callback query: %s", type(e).__name__)
            try:
                await context.bot.send_message(chat_id=chat_id, text=f"⚠️ 處理選項時發生錯誤：{str(e)[:200]}")
            except Exception as ex:
                logger.error(f"Could not send error message to telegram: {ex}")

    async def _answer_workshop(self, query: CallbackQuery, context: ContextTypes.DEFAULT_TYPE, chat_id: int):
        """An approval. The code in the button decides what it is about, not the text of the message."""
        _, code, option = query.data.split(":")
        text = await self._ask_workshop(
            lambda workshop, notify: workshop.answer(code, int(option), f"telegram_{chat_id}", notify), context, chat_id)
        label = _pressed_label(query)
        await context.bot.send_message(chat_id=chat_id, text=f"「{label}」：{text}" if label else text)

    async def _ask_workshop(
        self, request: Callable[[Workshop, StatusCallback], Awaitable[Optional[str]]], context: ContextTypes.DEFAULT_TYPE, chat_id: int
    ) -> Optional[str]:
        if self.workshop is None:
            return "自製工具的功能目前沒有開啟。"
        try:
            return await request(self.workshop, lambda message: self._send_message_or_buttons(context, chat_id, message))
        except Exception as error:
            logger.error("Error handling an answer: %s", type(error).__name__)
            return f"⚠️ 處理這個回答時發生錯誤（{type(error).__name__}）。"

    async def _send_message_or_buttons(self, context, chat_id: int, msg: str):
        """智慧傳送：偵測是否為按鈕 payload，若是則傳送 Inline Keyboard；否則傳送普通訊息。"""
        msg_strip = msg.strip()
        if msg_strip.startswith('{') and '"__type": "inline_keyboard"' in msg_strip:
            payload = json.loads(msg_strip)
            # Labels can exceed Telegram's 64 byte limit for callback data, so each button carries its number
            prefix = f"{payload.get('kind', _ANSWER_PREFIX)}:{payload['code']}:" if "code" in payload else ""
            keyboard = [
                [InlineKeyboardButton(text=label, callback_data=f"{prefix}{number}")]
                for number, label in enumerate(payload["options"])
            ]
            await context.bot.send_message(
                chat_id=chat_id, text=payload["text"], reply_markup=InlineKeyboardMarkup(keyboard)
            )
            return

        # 普通文字訊息
        if msg and msg.strip():
            await context.bot.send_message(chat_id=chat_id, text=msg)

    async def handle_document(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Accept the Google client secret and nothing else, so uploads cannot replace other files in storage."""
        if not update.message or not update.message.document:
            return
        chat_id = update.effective_chat.id
        document = update.message.document
        logger.info("Received document from %s", chat_id)
        try:
            if (document.file_size or 0) > _CREDENTIALS_SIZE_LIMIT:
                content = b""
            else:
                content = bytes(await (await document.get_file()).download_as_bytearray())
            if not _is_google_client_secret(content):
                await update.message.reply_text("目前只接受 Google 的 OAuth 用戶端憑證（client_secret JSON），這個檔案沒有儲存。")
                return
            await asyncio.to_thread(_save_google_credentials, content)
            response = await self.gateway.process(AgentEvent(
                event_id=str(uuid.uuid4()),
                source=InputSource.TELEGRAM,
                session_id=f"telegram_{chat_id}",
                content="系統通知：使用者上傳了 Google 憑證檔，已經存好。請繼續剛才的任務。",
            ), status_callback=lambda message: self._send_message_or_buttons(context, chat_id, message))
            await context.bot.send_message(chat_id=chat_id, text=response.content.strip() or "憑證檔已存好。")
        except Exception as error:
            logger.error("Error handling document: %s", type(error).__name__)
            await update.message.reply_text(f"處理檔案時發生錯誤（{type(error).__name__}），請再試一次。")

    async def handle_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.message or not update.message.text:
            logger.info("Update contains no message or text.")
            return
            
        chat_id = update.effective_chat.id
        user_text = update.message.text
        
        # Map Telegram chat_id to Agent session_id
        session_id = f"telegram_{chat_id}"
        
        # The text may contain a password, so only its length is logged
        logger.info("Received Telegram message from %s (%d characters)", chat_id, len(user_text))
        
        if self.workshop is not None:
            # The user announced this message as an answer, so no model has to guess what it belongs to
            answer = await self._ask_workshop(lambda workshop, notify: workshop.hear(user_text, session_id, notify), context, chat_id)
            if answer is not None:
                await context.bot.send_message(chat_id=chat_id, text=answer)
                return

        # Create Event
        event = AgentEvent(
            event_id=str(uuid.uuid4()),
            source=InputSource.TELEGRAM,
            session_id=session_id,
            content=user_text
        )
        
        # Provide real-time status updates via callback
        async def send_status(msg: str):
            await self._send_message_or_buttons(context, chat_id, msg)

        # Send to Gateway
        try:
            # Show "typing..." status
            try:
                await context.bot.send_chat_action(chat_id=chat_id, action="typing")
            except Exception as e:
                logger.warning(f"Failed to send typing action: {e}")
            
            response = await self.gateway.process(event, status_callback=send_status)
            
            # Guard against empty response (nothing to send)
            reply_content = response.content if response.content and response.content.strip() else None
            if reply_content:
                await context.bot.send_message(chat_id=chat_id, text=reply_content)
            elif not response.tool_calls:
                # 只有在「沒有文字」且「沒有呼叫工具」的情況下，才視為真正的沒有回應
                await context.bot.send_message(
                    chat_id=chat_id,
                    text="⚠️ AI 模型沒有回傳任何內容。\n"
                    "請再試一次。"
                )
            
        except Exception as e:
            # The message of the exception may quote what the user wrote, so only its type and origin are logged
            origin = "".join(traceback.format_tb(e.__traceback__))
            logger.error("Error processing Telegram message: %s\n%s", type(e).__name__, origin)
            # 主動回報錯誤細節，讓使用者與助理可以協作除錯
            short_err = html.escape(str(e)[:300])
            try:
                await update.message.reply_html(
                    f"⚠️ 我遇到了一個錯誤，需要請你協助：\n\n"
                    f"<b>錯誤類型</b>：<code>{type(e).__name__}</code>\n"
                    f"<b>訊息</b>：{short_err}\n\n"
                    f"如果你覺得這是系統問題，可以叫我查看 logs 或重新啟動相關服務。"
                )
            except Exception as ex:
                logger.error(f"Could not send error message to telegram: {ex}")


def _is_google_client_secret(content: bytes) -> bool:
    try:
        data = json.loads(content)
    except ValueError:
        return False
    return isinstance(data, dict) and any(isinstance(data.get(kind), dict) for kind in ("installed", "web"))


def _save_google_credentials(content: bytes) -> None:
    path = Path(settings.SESSION_STORAGE_PATH) / "google_credentials.json"
    with locked(path):
        replace_file(path, content)
