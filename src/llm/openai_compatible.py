import logging
from typing import Optional

import httpx

from src.core.interfaces import ChatModel, ChatModelError, ChatReply, ToolCall, ToolSpec

logger = logging.getLogger(__name__)

_ERROR_BODY_LIMIT = 300


class OpenAICompatibleChatModel(ChatModel):
    """Talks to Ollama, vLLM, llama.cpp, LM Studio or a hosted API through /chat/completions."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: Optional[str] = None,
        max_reply_tokens: int = 1024,
        reasoning_effort: str = "",
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._max_reply_tokens = max_reply_tokens
        self._reasoning_effort = reasoning_effort
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        # Reading has no limit of its own: the caller bounds the whole turn.
        self._client = httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(None, connect=5.0), transport=transport)

    async def complete(self, messages: list[dict], tools: list[ToolSpec], temperature: float) -> ChatReply:
        payload: dict = {
            "model": self._model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": self._max_reply_tokens,
        }
        if tools:
            payload["tools"] = [
                {
                    "type": "function",
                    "function": {"name": tool.name, "description": tool.description, "parameters": tool.parameters},
                }
                for tool in tools
            ]
        if self._reasoning_effort:
            payload["reasoning_effort"] = self._reasoning_effort

        try:
            response = await self._client.post(f"{self._base_url}/chat/completions", json=payload)
        except httpx.HTTPError as error:
            raise ChatModelError(f"無法連線到模型服務 {self._base_url}（{type(error).__name__}）") from error
        if response.status_code >= 400:
            logger.error("[Model] HTTP %s", response.status_code)
            raise ChatModelError(f"模型服務回傳 {response.status_code}：{response.text[:_ERROR_BODY_LIMIT]}")

        try:
            body = response.json()
            choice = body["choices"][0]
            message = choice["message"]
            usage = body.get("usage") or {}
            reply = ChatReply(
                content=(message.get("content") or "").strip(),
                tool_calls=[
                    ToolCall(
                        id=call.get("id") or f"call_{index}",
                        name=call["function"]["name"],
                        arguments=call["function"].get("arguments") or "{}",
                    )
                    for index, call in enumerate(message.get("tool_calls") or [])
                ],
                finish_reason=choice.get("finish_reason") or "stop",
                prompt_tokens=usage.get("prompt_tokens"),
                completion_tokens=usage.get("completion_tokens"),
                model=self._model,
            )
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as error:
            raise ChatModelError(f"模型服務的回應格式不符：{response.text[:_ERROR_BODY_LIMIT]}") from error

        logger.info(
            "[Model] prompt_tokens=%s completion_tokens=%s finish=%s tool_calls=%s",
            reply.prompt_tokens, reply.completion_tokens, reply.finish_reason,
            [call.name for call in reply.tool_calls],
        )
        return reply

    async def close(self) -> None:
        await self._client.aclose()
