import json

import httpx
import pytest

from src.core.interfaces import ChatModelError, ToolSpec
from src.llm.openai_compatible import OpenAICompatibleChatModel

USER = [{"role": "user", "content": "hi"}]


def model_answering(handler, **options):
    return OpenAICompatibleChatModel("http://model/v1/", "some-model", transport=httpx.MockTransport(handler), **options)


def answer(message, finish_reason="stop"):
    return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": finish_reason}]})


async def test_request_carries_model_tools_and_options():
    seen = {}

    def handler(request):
        seen.update(url=str(request.url), auth=request.headers.get("authorization"), body=json.loads(request.content))
        return answer({"content": " hello "})

    model = model_answering(handler, api_key="key", reasoning_effort="none")
    tool = ToolSpec("lookup", "finds things", {"type": "object", "properties": {}})
    reply = await model.complete(USER, [tool], 0.2)

    assert reply.content == "hello"
    assert seen["url"] == "http://model/v1/chat/completions"
    assert seen["auth"] == "Bearer key"
    assert seen["body"]["model"] == "some-model"
    assert seen["body"]["reasoning_effort"] == "none"
    assert seen["body"]["tools"][0]["function"]["name"] == "lookup"


async def test_optional_fields_are_left_out():
    def handler(request):
        body = json.loads(request.content)
        assert "tools" not in body and "reasoning_effort" not in body
        assert "authorization" not in request.headers
        return answer({"content": "ok"})

    assert (await model_answering(handler).complete(USER, [], 0.0)).content == "ok"


async def test_tool_calls_are_parsed():
    call = {"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": '{"a":1}'}}
    reply = await model_answering(lambda _: answer({"content": None, "tool_calls": [call]}, "tool_calls")).complete(USER, [], 0)
    assert (reply.content, reply.tool_calls[0].name, reply.tool_calls[0].arguments) == ("", "lookup", '{"a":1}')


def refuse(request):
    raise httpx.ConnectError("refused")


@pytest.mark.parametrize(
    "handler, expected",
    [
        (refuse, "無法連線"),
        (lambda _: httpx.Response(404, text="model not found"), "404"),
        (lambda _: httpx.Response(200, text="<html>"), "格式不符"),
        (lambda _: httpx.Response(200, json={"choices": []}), "格式不符"),
    ],
)
async def test_backend_problems_become_one_error_type(handler, expected):
    with pytest.raises(ChatModelError, match=expected):
        await model_answering(handler).complete(USER, [], 0)
