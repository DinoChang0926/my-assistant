"""One view over every tool source, rebuilt for each turn."""
import json
import logging
from dataclasses import dataclass
from typing import Any, Callable, Optional

from src.core.interfaces import (
    InvalidToolArguments, ToolContext, ToolOutcome, ToolSource, ToolSourceUnavailable, ToolSpec,
)
from src.tools.arguments import example_arguments, find_argument_problems

logger = logging.getLogger(__name__)

_RESULT_CHARACTER_LIMIT = 4000


@dataclass
class OpenToolbox:
    """The tools of a single turn."""
    specs: list[ToolSpec]
    unavailable: list[str]
    _owners: dict[str, ToolSource]
    _context: Optional[ToolContext]
    _mask: Callable[[str], str] = str

    async def call(self, name: str, arguments: dict) -> ToolOutcome:
        """Run a tool. Failures become text, so the model can react to them."""
        source = self._owners.get(name)
        if source is None or self._context is None:
            return rejected(f"沒有名為 {name} 的工具")
        schema = next(spec.parameters for spec in self.specs if spec.name == name)
        problems = find_argument_problems(schema, arguments)
        if problems:
            return self._reject(name, "；".join(problems), schema)
        logger.info("[Tool] start name=%s", name)
        try:
            result = await source.call(name, arguments, self._context)
        except InvalidToolArguments as error:
            return self._reject(name, str(error), schema)
        except Exception as error:
            # The message can quote the arguments, and those may contain a password
            logger.warning("[Tool] failed name=%s error=%s", name, type(error).__name__)
            return ToolOutcome(False, self._shown(f"工具執行失敗：{type(error).__name__}: {error}"))
        succeeded = not _reports_error(result)
        logger.info("[Tool] end name=%s succeeded=%s", name, succeeded)
        return ToolOutcome(succeeded, self._shown(_to_text(result)))

    def _shown(self, text: str) -> str:
        return self._mask(text)[:_RESULT_CHARACTER_LIMIT]

    @staticmethod
    def _reject(name: str, problem: str, schema: dict) -> ToolOutcome:
        logger.warning("[Tool] rejected name=%s", name)
        return rejected(problem, f"正確的格式範例：{json.dumps(example_arguments(schema), ensure_ascii=False)}")


def rejected(problem: str, advice: str = "") -> ToolOutcome:
    """A call that was refused before anything happened."""
    return ToolOutcome(False, f"工具沒有執行。{problem}。{advice}", problem)


class Toolbox:
    def __init__(self, sources: list[ToolSource], mask: Callable[[str], str] = str):
        self._sources = sources
        self._mask = mask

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
        return OpenToolbox(specs, unavailable, owners, context, self._mask)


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
