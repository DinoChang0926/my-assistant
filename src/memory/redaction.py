"""Remove credentials from messages before they are written to disk or sent to the model."""
import json
import re
from typing import Any, Callable

Mask = Callable[[str], str]

_WITHHELD = "（可能含有憑證，內容沒有保存）"
_SECRET_WORDS = re.compile(r"密碼|密码|憑證|金鑰|密鑰|password|passwd|secret|token|api.?key", re.IGNORECASE)


def mask_messages(messages: list[dict], mask: Mask) -> list[dict]:
    def mask_values(value: Any) -> Any:
        """Arguments are masked after parsing, so they stay valid JSON and keep their field names."""
        if isinstance(value, dict):
            return {key: mask_values(item) for key, item in value.items()}
        if isinstance(value, list):
            return [mask_values(item) for item in value]
        if value is None or isinstance(value, bool):
            return value
        masked = mask(str(value))
        return value if masked == str(value) else masked

    def mask_arguments(arguments: str) -> str:
        parsed = json.loads(arguments)
        masked = mask_values(parsed)
        return arguments if masked == parsed else json.dumps(masked, ensure_ascii=False)

    result = []
    for message in messages:
        copy = {**message, "content": mask(message.get("content") or "")}
        if message.get("tool_calls"):
            copy["tool_calls"] = [
                {**call, "function": {**call["function"], "arguments": mask_arguments(call["function"]["arguments"])}}
                for call in message["tool_calls"]
            ]
        result.append(copy)
    return result


def withhold_possible_secrets(messages: list[dict]) -> list[dict]:
    """
    For a failed turn. A password that was never stored is unknown, so it cannot be masked.
    The last message is the reason of the failure. It often mentions tokens, so it does not count.
    """
    if not _SECRET_WORDS.search(json.dumps(messages[:-1], ensure_ascii=False)):
        return messages
    return [{"role": "user", "content": _WITHHELD}, {"role": "assistant", "content": _WITHHELD}]
