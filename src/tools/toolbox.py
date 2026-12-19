"""One view over every tool source, rebuilt for each turn."""
import json
import logging
from dataclasses import dataclass
from typing import Any, Optional

from src.core.interfaces import ToolContext, ToolSource, ToolSourceUnavailable, ToolSpec

logger = logging.getLogger(__name__)

_RESULT_CHARACTER_LIMIT = 4000


@dataclass
class OpenToolbox:
    """The tools of a single turn."""
    specs: list[ToolSpec]
    unavailable: list[str]
    _owners: dict[str, ToolSource]
    _context: Optional[ToolContext]

    async def call(self, name: str, arguments: dict) -> tuple[bool, str]:
        """Run a tool. Failures become text, so the model can react to them."""
        source = self._owners.get(name)
        if source is None or self._context is None:
            return False, f"沒有名為 {name} 的工具"
        logger.info("[Tool] start name=%s", name)
        try:
            result = await source.call(name, arguments, self._context)
        except Exception as error:
            # The message can quote the arguments, and those may contain a password
            logger.warning("[Tool] failed name=%s error=%s", name, type(error).__name__)
            return False, f"工具執行失敗：{type(error).__name__}: {error}"[:_RESULT_CHARACTER_LIMIT]
        succeeded = not _reports_error(result)
        logger.info("[Tool] end name=%s succeeded=%s", name, succeeded)
        return succeeded, _to_text(result)[:_RESULT_CHARACTER_LIMIT]


class Toolbox:
    def __init__(self, sources: list[ToolSource]):
        self._sources = sources

    async def open(self, context: Optional[ToolContext]) -> OpenToolbox:
        """Collect the tools available now. A source that is down is reported, not fatal."""
        specs: list[ToolSpec] = []
        unavailable: list[str] = []
        owners: dict[str, ToolSource] = {}
        for source in self._sources:
            try:
                found = await source.list_specs(context)
            except ToolSourceUnavailable as error:
                logger.warning("[Toolbox] %s unavailable: %s", source.label, error)
                unavailable.append(source.label)
                continue
            for spec in found:
                if spec.name in owners:
                    logger.warning("[Toolbox] Ignoring duplicate tool %s from %s", spec.name, source.label)
                    continue
                owners[spec.name] = source
                specs.append(spec)
        return OpenToolbox(specs, unavailable, owners, context)


def _reports_error(result: Any) -> bool:
    """Many tools return ``{"status": "error"}`` instead of raising. MCP delivers it as JSON text."""
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            return False
    return isinstance(result, dict) and result.get("status") == "error"


def _to_text(result: Any) -> str:
    return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
