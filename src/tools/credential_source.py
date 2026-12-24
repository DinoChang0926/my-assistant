"""Lets the model read from services that need a login. It chooses a credential by name and never sees its value."""
import asyncio
import json
import logging
from typing import Any, Optional

import httpx

from src.core.interfaces import InvalidToolArguments, ToolContext, ToolSource, ToolSpec
from src.utils.credentials import Credential, CredentialError, CredentialStore
from src.utils.text import shorten

logger = logging.getLogger(__name__)

READ_SERVICE = "read_service"
_TIMEOUT_SECONDS = 30
_MAX_BYTES = 2_000_000
_SHOWN_CHARACTERS = 3000
# Shown first, because the rest of a long entry is cut off
_TELLING_FIELDS = ("name", "full_name", "title", "number", "state", "description")


class CredentialToolSource(ToolSource):
    label = "credentials"

    def __init__(self, store: CredentialStore, transport: Optional[httpx.AsyncBaseTransport] = None):
        self._store = store
        self._transport = transport

    async def list_specs(self, context: Optional[ToolContext]) -> list[ToolSpec]:
        try:
            credentials = await asyncio.to_thread(self._store.readable)
        except (CredentialError, OSError, ValueError) as error:
            # Not reported as unavailable: the model is told then that memory, search and calendar are down
            logger.error("[Credentials] They cannot be read: %s", error if isinstance(error, CredentialError) else type(error).__name__)
            return []
        return [_describe(credentials)] if credentials else []

    async def call(self, name: str, arguments: dict, context: ToolContext) -> Any:
        chosen = arguments["credential"]
        credential = (await asyncio.to_thread(self._store.readable)).get(chosen)
        if credential is None:
            raise InvalidToolArguments("credential 不是已存好的名稱")
        url = _address(credential.site, arguments["path"])
        # Before the request, so that no use can go unrecorded
        await asyncio.to_thread(self._store.record, "使用", chosen, f"{credential.site}{url.path}")
        status, text = await self._read(url, credential)
        text = _condense(self._store.mask(text))
        if status >= 300:
            reason = "它要求轉到別的網址，為了保護憑證沒有跟過去" if status < 400 else text
            raise RuntimeError(f"{credential.site} 回應 {status}：{reason}")
        # Not bare JSON: a "status": "error" in it would count as a failure of this tool
        return f"{credential.site} 的回應：\n{text}"

    async def _read(self, url: httpx.URL, credential: Credential) -> tuple[int, str]:
        headers = {credential.header: credential.header_value, "User-Agent": "my-assistant/0.2 (personal assistant)"}
        try:
            async with asyncio.timeout(_TIMEOUT_SECONDS), httpx.AsyncClient(
                trust_env=False, follow_redirects=False, timeout=_TIMEOUT_SECONDS, transport=self._transport,
            ) as client, client.stream("GET", url, headers=headers) as response:
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    content += chunk
                    if len(content) >= _MAX_BYTES:
                        break
                return response.status_code, content.decode(response.charset_encoding or "utf-8", "replace")
        except (httpx.HTTPError, OSError, LookupError) as error:
            # Its message may quote a header
            raise RuntimeError(f"無法讀取 {credential.site}：{type(error).__name__}") from None


def _describe(credentials: dict[str, Credential]) -> ToolSpec:
    available = "、".join(f"{name}（{credential.site}）" for name, credential in credentials.items())
    return ToolSpec(
        READ_SERVICE,
        f"用使用者存好的憑證，讀取需要登入的服務。只能讀取，不能新增或修改。使用者想利用存好的憑證或 Token 時直接用這個，不需要另外製作工具。可用的憑證：{available}",
        {
            "type": "object",
            "properties": {
                "credential": {"type": "string", "enum": list(credentials), "description": "憑證的名稱"},
                "path": {"type": "string", "description": "該網站的 API 路徑，例如 /user"},
            },
            "required": ["credential", "path"],
        },
    )


def _condense(text: str) -> str:
    """What fits into the context of a small model. Of a list every entry stays visible, not only the first ones."""
    if len(text) <= _SHOWN_CHARACTERS:
        return text
    try:
        data = _without_noise(json.loads(text))
    except (ValueError, RecursionError):
        return shorten(text, _SHOWN_CHARACTERS)
    if not isinstance(data, list) or not data:
        return shorten(json.dumps(data, ensure_ascii=False), _SHOWN_CHARACTERS)
    share = max(_SHOWN_CHARACTERS // len(data), 1)
    entries = [json.dumps(entry, ensure_ascii=False)[:share] for entry in data]
    return shorten(f"共 {len(data)} 筆，每筆只列出開頭：\n" + "\n".join(entries), _SHOWN_CHARACTERS + 200)


def _without_noise(data: Any) -> Any:
    """Addresses of other API calls are most of what GitHub sends."""
    if isinstance(data, dict):
        fields = dict.fromkeys((*(field for field in _TELLING_FIELDS if field in data), *data))
        return {field: _without_noise(data[field]) for field in fields
                if data[field] is not None and field not in ("url", "node_id") and not field.endswith("_url")}
    return [_without_noise(item) for item in data] if isinstance(data, list) else data


def _address(site: str, path: Any) -> httpx.URL:
    if not isinstance(path, str) or not path.strip():
        raise InvalidToolArguments("path 必須是路徑，例如 /user")
    home = httpx.URL(f"https://{site}/")
    try:
        url = home.join(path.strip())
    except httpx.InvalidURL as error:
        raise InvalidToolArguments("path 不是正確的路徑") from error
    # A whole address or one that begins with // can lead to another site
    if (url.scheme, url.netloc, url.userinfo) != (home.scheme, home.netloc, b""):
        raise InvalidToolArguments(f"這個憑證只能用在 {site}，path 只要填路徑")
    return url
