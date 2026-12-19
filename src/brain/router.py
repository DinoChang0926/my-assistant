from src.core.events import AgentEvent
from src.core.interfaces import AbstractRouter, RouteConfig
from src.core.roles import RoleRegistry

_ARCHITECTURE_KEYWORDS = frozenset({"架構圖", "mermaid", "目錄結構"})


class IntentClassifier(AbstractRouter):
    """Keyword router: explicit diagram requests go to the architect, everything else to the supervisor."""

    async def route(self, event: AgentEvent) -> RouteConfig:
        content = event.content.lower()
        if any(keyword in content for keyword in _ARCHITECTURE_KEYWORDS):
            return RouteConfig(intent="architecture", role=RoleRegistry.ARCHITECT_STRICT)
        return RouteConfig(intent="general", role=RoleRegistry.SUPERVISOR)
