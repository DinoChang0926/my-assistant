"""What every coding agent with a command line has in common.

To support another one, derive from CliAgent: say which command to run and how to read what it printed.
"""
import asyncio
import logging
import os
from abc import abstractmethod
from pathlib import Path
from typing import Optional

from jsonschema import Draft202012Validator

from src.core.interfaces import AgentAnswer, CodingAgent, CodingAgentError

logger = logging.getLogger(__name__)

# Everything else stays here: the environment of the assistant holds the keys of its other services
_PASSED_ON = (
    "PATH", "HOME", "LANG", "TZ",
    # For programs on Windows
    "SYSTEMROOT", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP",
)
_DETAIL_LIMIT = 300


class CliAgent(CodingAgent):
    label: str

    def __init__(self, working_directory: Path, credentials: dict[str, str], timeout_seconds: float = 300.0):
        """``working_directory`` should be empty, because these programs look around in it.

        ``credentials`` are the only settings of the assistant that the program gets to see.
        """
        self._working_directory = working_directory
        self._environment = {name: os.environ[name] for name in _PASSED_ON if name in os.environ} | credentials
        self._timeout_seconds = timeout_seconds

    @abstractmethod
    def _command(self, answer_schema: dict, conversation: Optional[str]) -> list[str]:
        """The program and its options. The prompt is sent to its standard input."""

    @abstractmethod
    def _read(self, output: str, exit_code: int) -> AgentAnswer:
        """Raise CodingAgentError if the program reports a failure, ValueError, KeyError or TypeError if the output has another form."""

    async def ask(self, prompt: str, answer_schema: dict, conversation: Optional[str] = None) -> AgentAnswer:
        output, errors, exit_code = await self._run(self._command(answer_schema, conversation), prompt)
        try:
            answer = self._read(output, exit_code)
        except (ValueError, KeyError, TypeError) as error:
            detail = (errors.strip() or output.strip())[-_DETAIL_LIMIT:]
            raise CodingAgentError(f"{self.label} 的回應格式不符（離場碼 {exit_code}）：{detail}") from error
        # Not every program enforces the schema
        problem = next(Draft202012Validator(answer_schema).iter_errors(answer.content), None)
        if problem:
            raise CodingAgentError(f"{self.label} 的答案不符合要求的格式：{problem.message[:_DETAIL_LIMIT]}")
        return answer

    async def _run(self, command: list[str], prompt: str) -> tuple[str, str, int]:
        self._working_directory.mkdir(parents=True, exist_ok=True)
        try:
            process = await asyncio.create_subprocess_exec(
                *command, cwd=self._working_directory, env=self._environment,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        except OSError as error:
            raise CodingAgentError(f"無法啟動 {self.label}（{type(error).__name__}），請確認已經安裝。") from error
        try:
            async with asyncio.timeout(self._timeout_seconds):
                output, errors = await process.communicate(prompt.encode("utf-8"))
        except TimeoutError as error:
            raise CodingAgentError(f"{self.label} 超過 {self._timeout_seconds:.0f} 秒沒有回答。") from error
        finally:
            # Also when the assistant is shutting down
            if process.returncode is None:
                process.kill()
                await process.wait()
        logger.info("[Agent] %s exit=%s characters=%s", self.label, process.returncode, len(output))
        return output.decode("utf-8", "replace"), errors.decode("utf-8", "replace"), process.returncode
