import json

from src.core.interfaces import InvalidToolArguments
from src.tools.base import BaseTool

MAX_OPTIONS = 8
LABEL_LENGTH_LIMIT = 32


class SendTelegramButtonsTool(BaseTool):
    """Shows a question with one button per option. The pressed label comes back as the next message."""
    name: str = "send_telegram_buttons"
    category: str = "telegram_ui"
    description: str = "傳送選項按鈕給使用者點選。需要使用者確認或從選項中挑選時使用，例如「確認、取消」。"

    @property
    def parameters(self) -> dict:
        # Kept flat on purpose: the local model could not fill in nested lists of button objects
        return {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "按鈕上方的問題或說明"},
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": f"每個按鈕上的文字，最多 {MAX_OPTIONS} 個，每個最多 {LABEL_LENGTH_LIMIT} 字，例如 [\"確認\", \"取消\"]",
                },
            },
            "required": ["text", "options"],
        }

    async def execute(self, **kwargs) -> dict:
        text, options = kwargs.get("text"), kwargs.get("options")
        if not isinstance(text, str) or not text.strip():
            raise InvalidToolArguments("缺少 text")
        if not isinstance(options, list) or not all(isinstance(option, str) and option.strip() for option in options):
            raise InvalidToolArguments('options 必須是文字列表，例如 ["確認", "取消"]')
        options = list(dict.fromkeys(option.strip() for option in options))
        if not 1 <= len(options) <= MAX_OPTIONS:
            raise InvalidToolArguments(f"options 必須有 1 到 {MAX_OPTIONS} 個")
        if any(len(option) > LABEL_LENGTH_LIMIT for option in options):
            raise InvalidToolArguments(f"每個選項最多 {LABEL_LENGTH_LIMIT} 字，請縮短")

        # telegram_bot.py recognises this form and turns it into buttons
        await kwargs["status_callback"](json.dumps({"__type": "inline_keyboard", "text": text, "options": options}))
        return {"status": "success", "message": f"已傳送 {len(options)} 個按鈕，等待使用者點選。不要再重複列出選項。"}
