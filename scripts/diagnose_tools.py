"""List the tools the assistant can load. Output also goes to scripts/diagnose_output.txt for log_reader.

Run from anywhere: python scripts/diagnose_tools.py
MCP tools are listed only while the service is running.
"""
import asyncio
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from src.tools.mcp_source import McpToolSource
from src.tools.registry import ToolRegistry
from src.tools.toolbox import Toolbox


async def main() -> None:
    registry = ToolRegistry()
    await registry.refresh()
    toolbox = await Toolbox([registry, McpToolSource("http://127.0.0.1:8001/sse")]).open(None)

    lines = [f"{spec.name} ({spec.category})" for spec in toolbox.specs]
    lines += [f"UNAVAILABLE source: {label}" for label in toolbox.unavailable]
    report = "\n".join(lines) + "\n"
    Path(__file__).with_name("diagnose_output.txt").write_text(report, encoding="utf-8")
    print(report, end="")


if __name__ == "__main__":
    asyncio.run(main())
