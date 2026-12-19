import logging
import asyncio
import uuid
import json
import html
import traceback
from pathlib import Path
from typing import Optional
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, ApplicationBuilder, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes,
    MessageHandler, TypeHandler, filters,
)
from src.config import settings
from src.core.events import AgentEvent, InputSource
from src.perception.gateway import UnifiedGateway
from src.utils.json_store import locked, replace_file

logger = logging.getLogger(__name__)

_CREDENTIALS_SIZE_LIMIT = 100_000

class TelegramBot:
    """
    Telegram Bot Interface for the Agent.
    Connects Telegram updates to the UnifiedGateway.
    """
    
    def __init__(self, gateway: UnifiedGateway):
        self.gateway = gateway
        self.app: Optional[Application] = None
        self.bot_token = settings.TELEGRAM_BOT_TOKEN
        self.allowed_users = settings.telegram_allowed_users

    async def initialize(self):
        """Initialize the bot application."""
        if not self.bot_token:
            return
        logger.info("Initializing Telegram Bot...")
        self.app = ApplicationBuilder().token(self.bot_token).build()
        
        if not self.allowed_users:
            logger.warning("TELEGRAM_ALLOWED_USER_IDS is empty, so the bot refuses everybody")

        # Handlers. The lower group runs first and covers every kind of update.
        self.app.add_handler(TypeHandler(Update, self.refuse_strangers), group=-1)
        self.app.add_handler(CommandHandler('start', self.handle_start))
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
        )

    async def handle_callback_query(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        """Handle Inline Keyboard button clicks."""
        query = update.callback_query
        try:
            await query.answer()  # Acknowledge the button press (removes loading state)
        except Exception as e:
            logger.warning(f"Failed to answer callback query (could be a timeout): {e}")

        chat_id = update.effective_chat.id
        callback_data = query.data
        session_id = f"telegram_{chat_id}"
        
        logger.info("Received callback query from %s", chat_id)
        
        # Show which button was pressed by editing the original message
        original_text = query.message.text or ""
        safe_original = html.escape(original_text)
        safe_callback = html.escape(callback_data)
        
        try:
            await query.edit_message_text(
                text=f"{safe_original}\n\n✅ 你選擇了：<b>{safe_callback}</b>",
                parse_mode="HTML",
                reply_markup=None  # Remove the keyboard after selection
            )
        except Exception as e:
            logger.warning(f"Failed to edit message text: {e}")
        
        # 避免 Callback data 過長導致 LLM 解析失敗或 400
        safe_pass_data = callback_data[:200] + "..." if len(callback_data) > 200 else callback_data
        
        # Send the selected option to the AI agent as if user typed it, but with explicit system hint
        event = AgentEvent(
            event_id=str(uuid.uuid4()),
            source=InputSource.TELEGRAM,
            session_id=session_id,
            content=f"[System Reminder: User clicked an inline button with payload/value: '{safe_pass_data}'. Please process this selection and respond to the user immediately.]"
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
                await self._send_message_or_buttons(context, chat_id, reply_content)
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

    async def _send_message_or_buttons(self, context, chat_id: int, msg: str):
        """智慧傳送：偵測是否為按鈕 payload，若是則傳送 Inline Keyboard；否則傳送普通訊息。"""
        # 偵測特殊按鈕 payload - AI 的回覆有時會夾帶額外空白或換行
        msg_strip = msg.strip()
        if msg_strip.startswith('{') and '"__type": "inline_keyboard"' in msg_strip:
            try:
                payload = json.loads(msg_strip)
                keyboard = []
                for row in payload.get("keyboard", []):
                    btn_row = []
                    for b in row:
                        raw_cb = b.get("callback_data", b["text"])
                        # Telegram API 嚴格限制 callback_data 最長 64 bytes，這裡做安全截斷
                        safe_cb = raw_cb.encode('utf-8')[:64].decode('utf-8', 'ignore') if isinstance(raw_cb, str) else str(raw_cb)[:64]
                        btn_row.append(InlineKeyboardButton(text=str(b.get("text", "Button"))[:32], callback_data=safe_cb))
                    keyboard.append(btn_row)
                reply_markup = InlineKeyboardMarkup(keyboard)
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=payload.get("text", "請選擇："),
                    reply_markup=reply_markup
                )
                return
            except Exception as e:
                logger.warning(f"Failed to parse button payload, falling back to text: {e}")
        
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
            await self._send_message_or_buttons(context, chat_id, response.content.strip() or "憑證檔已存好。")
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
                await self._send_message_or_buttons(context, chat_id, reply_content)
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
