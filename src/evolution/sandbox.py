"""Client of the container that runs tools written by the model (see sandbox/server.py)."""
import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Optional

# Longer than the limit inside the sandbox, so a slow tool is reported as slow and not as a broken sandbox
_ANSWER_SECONDS = 15
_MAX_ANSWER_BYTES = 2 * 1024 * 1024
# Checked here because the tool can write any outcome it likes
_MAX_RESULT_CHARACTERS = 20_000
_MAX_ERROR_CHARACTERS = 500
_MAX_TRACE_LINES = 60
_MAX_LINE_CHARACTERS = 400


class SandboxUnavailable(Exception):
    """The sandbox did not answer. Says nothing about the tool."""


@dataclass
class ToolRun:
    """The outcome of one call. All of it was written by the tool and is not trustworthy."""
    result: Any = None
    error: Optional[str] = None
    trace: list[str] = field(default_factory=list)


class Sandbox:
    def __init__(self, socket_path: str):
        self._socket_path = socket_path
        # The sandbox runs one tool at a time. Waiting here keeps the wait out of the time limit.
        self._lock = asyncio.Lock()

    async def run(self, source: str, arguments: dict, trace: bool = False) -> ToolRun:
        """Call ``run(**arguments)`` of the source. ``trace`` records what happened inside."""
        request = json.dumps({"source": source, "arguments": arguments, "trace": trace}).encode() + b"\n"
        async with self._lock:
            try:
                async with asyncio.timeout(_ANSWER_SECONDS):
                    answer = await self._exchange(request)
            except (OSError, ValueError, TimeoutError) as error:
                raise SandboxUnavailable(f"隔離環境沒有回應：{type(error).__name__}") from error
        return read_answer(answer)

    async def _exchange(self, request: bytes) -> bytes:
        reader, writer = await asyncio.open_unix_connection(self._socket_path, limit=_MAX_ANSWER_BYTES)
        try:
            writer.write(request)
            await writer.drain()
            return await reader.readline()
        finally:
            writer.close()


def read_answer(answer: bytes) -> ToolRun:
    if not answer:
        raise SandboxUnavailable("隔離環境沒有回應")
    try:
        outcome = json.loads(answer)
        output, exit_code, timed_out = outcome["output"], outcome["exit_code"], outcome["timed_out"]
    except (ValueError, KeyError, TypeError, RecursionError) as error:
        # Cut off, for example because the container was stopped
        raise SandboxUnavailable(f"隔離環境的回應不完整：{type(error).__name__}") from error
    if timed_out:
        return ToolRun(error="Timeout: 執行時間過長")
    try:
        written = json.loads(output)
        size = len(json.dumps(written.get("result"))) if isinstance(written, dict) else 0
    except (ValueError, TypeError, RecursionError):
        written, size = None, 0
    if not isinstance(written, dict) or ("result" in written) == ("error" in written):
        return ToolRun(error=f"NoResult: 工具沒有留下結果（離場碼 {exit_code}），可能超過記憶體或時間上限")
    if size > _MAX_RESULT_CHARACTERS:
        return ToolRun(error="ResultTooLarge: 回傳值太大")
    trace = written.get("trace")
    return ToolRun(
        result=written.get("result"),
        error=str(written["error"])[:_MAX_ERROR_CHARACTERS] if "error" in written else None,
        trace=[str(line)[:_MAX_LINE_CHARACTERS] for line in trace[:_MAX_TRACE_LINES]] if isinstance(trace, list) else [],
    )
