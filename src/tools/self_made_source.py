"""The tools the assistant made itself, and the two tools to make and choose them."""
import asyncio
import logging
import re
from typing import Any, Callable, Iterable, Optional

from jsonschema import Draft202012Validator

from src.core.interfaces import InvalidToolArguments, ToolContext, ToolSource, ToolSpec
from src.core.replies import MAKE_TOOL, MAKING_STARTED
from src.evolution.sandbox import Sandbox
from src.evolution.store import ToolStore
from src.evolution.workshop import CHOOSE_TOOL_VERSION, SEEN_THROUGH_API, Workshop
from src.utils.credentials import CredentialError

logger = logging.getLogger(__name__)

_CREDENTIAL_WORDS = re.compile(r"token|憑證|金鑰|密鑰", re.IGNORECASE)

_MAKE = ToolSpec(
    MAKE_TOOL,
    "製作或修改一個自製工具。只適合計算或處理文字，不能連網、讀寫檔案或使用憑證。"
    "使用者明確要求做工具或修改自製工具時使用；只是缺少功能時，先問他要不要做。需要幾分鐘，過程中會直接詢問使用者。",
    {
        "type": "object",
        "properties": {
            "request": {
                "type": "string",
                "description": "照抄使用者說的要求、規則和例子，不要自己補充或解釋，例如「計算字數，中文一個字算一個，英文一個單字算一個」。修改時寫出工具名稱",
            }
        },
        "required": ["request"],
    },
    "self_made",
)
_CHOOSE = ToolSpec(
    CHOOSE_TOOL_VERSION,
    "讓使用者選擇自製工具要使用哪一個核准過的版本，或停用它。使用者想退回舊版或停用自製工具時使用。",
    {
        "type": "object",
        "properties": {"name": {"type": "string", "description": "自製工具的名稱，例如 count_words"}},
        "required": ["name"],
    },
    "self_made",
)


class SelfMadeToolError(Exception):
    """A self-made tool failed in the sandbox."""


class SelfMadeToolSource(ToolSource):
    label = "self_made"

    def __init__(
        self, store: ToolStore, sandbox: Sandbox, workshop: Workshop, credential_names: Callable[[], Iterable[str]] = tuple,
    ):
        self._store = store
        self._sandbox = sandbox
        self._workshop = workshop
        self._credential_names = credential_names
        self._tools: dict[str, dict] = {}

    async def list_specs(self, context: Optional[ToolContext]) -> list[ToolSpec]:
        try:
            tools = await asyncio.to_thread(self._store.enabled_tools)
        except (OSError, ValueError) as error:
            # Not reported as unavailable: the model is told then that memory, search and calendar are down
            logger.error("[Workshop] The self-made tools cannot be read: %s", type(error).__name__)
            tools = []
        self._tools = {tool["name"]: tool for tool in tools}
        return [
            _MAKE, _CHOOSE,
            *(ToolSpec(tool["name"], f"{tool['description']}回傳：{tool['returns']}", tool["parameters"], "self_made") for tool in tools),
        ]

    async def call(self, name: str, arguments: dict, context: ToolContext) -> Any:
        if name == _MAKE.name:
            request = arguments["request"]
            if not isinstance(request, str) or not request.strip():
                raise InvalidToolArguments("request 不能是空的")
            credential = await asyncio.to_thread(self._credential_in, request)
            if credential is not None:
                # The description says so too, but a small model repeats what it did earlier in the conversation
                return {"status": "error", "message": (
                    f"沒有開始製作，也沒有讀取任何資料。只要回覆他：「不需要另外做工具，我已經可以用你存好的 {credential} 憑證讀取資料。"
                    f"直接告訴我想看什麼就好，例如：用 {credential} 看我的帳號資料。如果是要做只處理文字的工具，請換個不提 Token 或憑證的說法。」"
                )}
            self._workshop.start(request, context)
            if context.status_callback is None:
                return f"已經開始製作，還沒有做好。{SEEN_THROUGH_API}"
            return f"已經開始製作，還沒有做好，使用者現在不需要做任何事。只要回覆他：「{MAKING_STARTED}」"
        if name == _CHOOSE.name:
            return await self._workshop.ask_version(arguments["name"], context)
        tool = self._tools[name]
        # Other tools convert "5" to a number themselves. These programs were only tested with the right types
        if not Draft202012Validator(tool["parameters"]).is_valid(arguments):
            raise InvalidToolArguments("欄位名稱與型別必須和說明完全相同，文字不能代替數字")
        run = await self._sandbox.run(tool["source"], arguments)
        if run.error is not None:
            raise SelfMadeToolError(run.error)
        return {"result": run.result}

    def _credential_in(self, request: str) -> Optional[str]:
        """The stored credential this request wants to use."""
        if not _CREDENTIAL_WORDS.search(request):
            return None
        try:
            return next((name for name in self._credential_names() if name.lower() in request.lower()), None)
        except (CredentialError, OSError, ValueError):
            return None
