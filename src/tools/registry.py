import asyncio
import importlib
import importlib.util
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.core.interfaces import ToolContext, ToolSource, ToolSpec
from src.tools.base import BaseTool

logger = logging.getLogger(__name__)


class ToolRegistry(ToolSource):
    """Tools that run inside the main process.

    These need the conversation itself, such as its status callback.
    Everything else belongs to the MCP server in ``my-tools/``.
    """

    label = "local"

    def __init__(self, static_path: Optional[Path] = None):
        self._tools: Dict[str, BaseTool] = {}
        self._lock = asyncio.Lock()
        self._broken_modules: set = set()
        self.static_path = static_path or Path(__file__).parent / "static"

    def get_tool(self, name: str) -> Optional[BaseTool]:
        return self._tools.get(name)

    def list_tools(self) -> List[str]:
        return list(self._tools)

    async def list_specs(self, context: Optional[ToolContext]) -> list[ToolSpec]:
        return [
            ToolSpec(tool.name, tool.description, tool.parameters, tool.category)
            for tool in self._tools.values()
            if context is None or self._is_usable(tool, context)
        ]

    async def call(self, name: str, arguments: dict, context: ToolContext) -> Any:
        # Ours go last, so the model cannot supply its own callback or session.
        return await self._tools[name].execute(
            **{**arguments, "status_callback": context.status_callback, "caller_session_id": context.session_id}
        )

    @staticmethod
    def _is_usable(tool: BaseTool, context: ToolContext) -> bool:
        if tool.category not in context.role.allowed_categories:
            return False
        # Buttons can only reach the user through the chat channel's callback.
        return tool.category != "telegram_ui" or context.status_callback is not None

    async def refresh(self) -> dict:
        """Load the tool modules in ``static_path`` again."""
        async with self._lock:
            self._tools = {}
            self._load_from_directory(self.static_path, "static_tool_")
            logger.info("Local tools loaded: %s", self.list_tools())
            return {"status": "ok", "tool_count": len(self._tools), "tools": self.list_tools()}

    def _load_from_directory(self, directory: Path, prefix: str):
        importlib.invalidate_caches()
        for file in sorted(directory.rglob("*.py")):
            if file.name.startswith("__"):
                continue
            if str(file) in self._broken_modules:
                logger.warning("Skipping known-broken module: %s", file.name)
                continue

            module_name = file.stem if file.stem.startswith(prefix) else f"{prefix}{file.stem}"
            try:
                spec = importlib.util.spec_from_file_location(module_name, str(file))
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                spec.loader.exec_module(module)
            except Exception as error:
                logger.error("Failed to load module %s from %s: %s", module_name, file, error)
                self._broken_modules.add(str(file))
                continue
            self._add_tools_of(module)

    def _add_tools_of(self, module: Any):
        for class_name, candidate in vars(module).items():
            if not (isinstance(candidate, type) and issubclass(candidate, BaseTool) and candidate is not BaseTool):
                continue
            try:
                tool = candidate()
                schema_error = find_schema_error(tool.parameters)
                if schema_error:
                    logger.error("Tool %s has an invalid schema: %s", tool.name, schema_error)
                    continue
                self._tools[tool.name] = tool
            except Exception as error:
                logger.error("Error instantiating tool %s: %s", class_name, error)


def find_schema_error(schema: Any, path: str = "parameters") -> str:
    """Return the first problem that makes chat backends reject a tool schema, or an empty string."""
    if not isinstance(schema, dict):
        return f"'{path}' must be an object"
    if schema.get("type") == "array" and "items" not in schema:
        return f"array at '{path}' is missing 'items'"
    if schema.get("type") == "object" and "properties" not in schema:
        return f"object at '{path}' is missing 'properties'"
    for name, child in schema.get("properties", {}).items():
        error = find_schema_error(child, f"{path}.{name}")
        if error:
            return error
    if isinstance(schema.get("items"), dict):
        return find_schema_error(schema["items"], f"{path}[]")
    return ""
