import json
from pathlib import Path
from typing import Optional

from src.core.interfaces import AgentAnswer, CodingAgentError
from src.llm.cli_agent import CliAgent

_REASON_LIMIT = 300
# Giving the answer in the asked form counts as the second one (seen with Claude Code 2.1.352)
_TURNS_OF_AN_ANSWER = 2


class ClaudeCli(CliAgent):
    """Claude Code in print mode, without tools: it can only answer, not read files or run anything."""

    label = "Claude"

    def __init__(self, model: str, instructions: str, working_directory: Path, credentials: dict[str, str], program: str = "claude", keeps_conversations: bool = True, **options):
        super().__init__(working_directory, credentials, **options)
        self._model = model
        self._instructions = instructions
        self._program = program
        self._keeps_conversations = keeps_conversations

    def _command(self, answer_schema: dict, conversation: Optional[str]) -> list[str]:
        command = [
            self._program, "--print", "--output-format", "json", "--json-schema", json.dumps(answer_schema),
            "--model", self._model, "--system-prompt", self._instructions,
            # No tools, and nothing from the settings of whoever is signed in on this computer
            "--tools", "", "--safe-mode", "--strict-mcp-config", "--disable-slash-commands",
        ]
        if not self._keeps_conversations:
            command.append("--no-session-persistence")
        return [*command, "--resume", conversation] if conversation else command

    def _read(self, output: str, exit_code: int) -> AgentAnswer:
        reply = json.loads(output)
        # "subtype" says success even when the sign-in failed
        if exit_code != 0 or reply["is_error"]:
            status = reply.get("api_error_status")
            code = f"（狀態碼 {status}）" if isinstance(status, int) else ""
            raise CodingAgentError(f"{self.label} 沒有完成{code}", str(reply.get("result"))[:_REASON_LIMIT])
        # [推論] Left out when Claude declines to answer
        if "structured_output" not in reply:
            raise CodingAgentError(f"{self.label} 沒有給出答案", str(reply.get("result"))[:_REASON_LIMIT])
        return AgentAnswer(reply["structured_output"], reply["session_id"], reply.get("num_turns", 0) > _TURNS_OF_AN_ANSWER)
