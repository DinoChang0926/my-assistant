"""Contracts between layers. Implementations live in their own packages."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from src.core.events import AgentEvent
from src.core.roles import AgentRole

StatusCallback = Callable[[str], Awaitable[None]]


@dataclass
class RouteConfig:
    """Outcome of intent routing."""
    intent: str
    role: AgentRole


class AbstractRouter(ABC):
    @abstractmethod
    async def route(self, event: AgentEvent) -> RouteConfig:
        pass


# --- Language model -------------------------------------------------------

@dataclass(frozen=True)
class ToolSpec:
    """What a model needs to know to call a tool. ``parameters`` is a JSON Schema object."""
    name: str
    description: str
    parameters: dict
    category: str = "general"


@dataclass(frozen=True)
class ToolCall:
    """A call requested by the model. ``arguments`` is raw JSON text and may be malformed."""
    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class ChatReply:
    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str = "stop"
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    model: str = ""
    instead_of: str = ""
    """Why the preferred model did not answer. Only set by a backup."""


class ChatModelError(Exception):
    """The model backend could not produce a usable reply."""
    instead_of: str = ""
    """Why the preferred model did not answer either. Only set by a backup."""


class ChatModel(ABC):
    """A chat backend. Messages use the OpenAI chat format."""

    @abstractmethod
    async def complete(self, messages: list[dict], tools: list[ToolSpec], temperature: float) -> ChatReply:
        """Return one reply, or raise ChatModelError."""

    async def close(self) -> None:
        """Release connections. Backends without any keep this default."""


# --- Coding agent ---------------------------------------------------------

@dataclass(frozen=True)
class AgentAnswer:
    content: dict
    """Fits the schema that was asked for."""
    conversation: str
    """Pass it to the next request to continue. It means nothing to any other agent."""
    tried_tools: bool = False
    """It called a tool, although it has none, and may believe now that something is broken."""


class CodingAgentError(Exception):
    """The agent gave no usable answer. The message can be shown to the user."""

    def __init__(self, reason: str, detail: str = ""):
        """``detail`` may quote the conversation. ``reason`` never does, so it can be logged and stored."""
        super().__init__(f"{reason}：{detail}" if detail else reason)
        self.reason = reason


class CodingAgent(ABC):
    """A stronger model that writes programs. It remembers the conversation itself, unlike a ChatModel."""

    @abstractmethod
    async def ask(self, prompt: str, answer_schema: dict, conversation: Optional[str] = None) -> AgentAnswer:
        """Begin a conversation or continue one. Raises CodingAgentError."""


# --- Tools ----------------------------------------------------------------

@dataclass(frozen=True)
class ToolContext:
    """Who is asking. Never supplied by the model."""
    session_id: str
    role: AgentRole
    status_callback: Optional[StatusCallback] = None


class ToolSourceUnavailable(Exception):
    """The whole source is unreachable, as opposed to one tool failing."""


class InvalidToolArguments(ValueError):
    """Raised by a tool before it has done anything, so the call can be corrected and repeated safely."""


@dataclass(frozen=True)
class ToolOutcome:
    succeeded: bool
    text: str
    """What the model is told."""
    problem: str = ""
    """Why the call was rejected. Only set if the tool did nothing, so repeating it is safe."""


class ToolSource(ABC):
    """A place tools come from. Re-read every turn, so tools may appear or vanish between turns."""

    label: str

    @abstractmethod
    async def list_specs(self, context: Optional[ToolContext]) -> list[ToolSpec]:
        """Tools usable in this context, or every tool when context is None."""

    @abstractmethod
    async def call(self, name: str, arguments: dict, context: ToolContext) -> Any:
        """Run a tool. Raises on failure."""


class AbstractTool(ABC):
    @property
    @abstractmethod
    def name(self) -> str:
        pass

    @property
    @abstractmethod
    def description(self) -> str:
        pass

    @property
    @abstractmethod
    def parameters(self) -> dict:
        pass

    @abstractmethod
    async def execute(self, **kwargs) -> dict:
        pass
