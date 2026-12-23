"""Remove credentials from a turn before it is written to disk."""
import json
import re
from typing import Any

_MASK = "[已遮蔽]"
_WITHHELD = "（可能含有憑證，內容沒有保存）"
_STORE_TOOL = "secret_manager_store"
_SECRET_WORDS = re.compile(r"密碼|密码|憑證|金鑰|密鑰|password|passwd|secret|token|api.?key", re.IGNORECASE)


def redact_secrets(messages: list[dict]) -> list[dict]:
    """Mask every password that was stored in this turn, wherever it appears in the turn."""
    secrets = _find_secrets(messages)
    if not secrets:
        return messages

    # The model sometimes changes the case when it repeats a value
    pattern = re.compile("|".join(map(re.escape, secrets)), re.IGNORECASE)

    def mask(text: str) -> str:
        return pattern.sub(_MASK, text)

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
        return json.dumps(mask_values(json.loads(arguments)), ensure_ascii=False)

    redacted = []
    for message in messages:
        copy = {**message, "content": mask(message.get("content") or "")}
        if message.get("tool_calls"):
            copy["tool_calls"] = [
                {**call, "function": {**call["function"], "arguments": mask_arguments(call["function"]["arguments"])}}
                for call in message["tool_calls"]
            ]
        redacted.append(copy)
    return redacted


def withhold_possible_secrets(messages: list[dict]) -> list[dict]:
    """
    For a failed turn, whose password may not have been stored yet, so its value is unknown.
    The last message is the reason of the failure. It often mentions tokens, so it does not count.
    """
    if not _SECRET_WORDS.search(json.dumps(messages[:-1], ensure_ascii=False)):
        return messages
    return [{"role": "user", "content": _WITHHELD}, {"role": "assistant", "content": _WITHHELD}]


def _find_secrets(messages: list[dict]) -> list[str]:
    found: set[str] = set()
    for message in messages:
        for call in message.get("tool_calls") or []:
            function = call["function"]
            if function["name"] == _STORE_TOOL:
                arguments = json.loads(function["arguments"])
                if isinstance(arguments, dict):
                    found.add(str(arguments.get("password") or ""))
    # Tool results are JSON text, where the value may be escaped, so mask every spelling. Longest first.
    spellings = {
        spelling
        for secret in found if secret.strip()
        for spelling in (secret, json.dumps(secret)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1])
    }
    return sorted(spellings, key=len, reverse=True)
