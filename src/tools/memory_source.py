"""Lets the model propose changes to the long-term memory. The user confirms each of them."""
from typing import Any, Optional

from src.core.interfaces import ToolContext, ToolSource, ToolSpec
from src.memory.keeper import TEXT_LIMIT, MemoryKeeper

REMEMBER = "remember"
FORGET = "forget"


class MemoryToolSource(ToolSource):
    label = "memory"

    def __init__(self, keeper: MemoryKeeper):
        self._keeper = keeper

    async def list_specs(self, context: Optional[ToolContext]) -> list[ToolSpec]:
        return _SPECS

    async def call(self, name: str, arguments: dict, context: ToolContext) -> Any:
        if name == REMEMBER:
            return await self._keeper.propose(
                arguments["text"], arguments.get("replaces"), context.session_id, context.status_callback)
        return await self._keeper.propose_removal(arguments["number"], context.session_id, context.status_callback)


_SPECS = [
    ToolSpec(
        REMEMBER,
        "提議長期記住一件關於使用者的事，由使用者按按鈕決定。使用者要求記住，或明確說出長期不變的個人資訊時使用。",
        {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": f"一句完整的話，只寫一件事，最多 {TEXT_LIMIT} 字，例如「對花生過敏」「住在高雄」",
                },
                "replaces": {
                    "type": "integer",
                    "description": "這件事更新了「你已經記得的事」裡的某一筆，或和它互相矛盾時，填那一筆的編號，例如 3。全新的事不用填",
                },
            },
            "required": ["text"],
        },
    ),
    ToolSpec(
        FORGET,
        "提議刪除一筆長期記憶，由使用者按按鈕決定。使用者要求忘記某件事時使用。",
        {
            "type": "object",
            "properties": {
                "number": {"type": "integer", "description": "「你已經記得的事」裡的編號，例如 3"},
            },
            "required": ["number"],
        },
    ),
]
