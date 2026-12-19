import pytest

from src.brain.router import IntentClassifier
from src.core.events import AgentEvent, InputSource
from src.core.roles import RoleRegistry


@pytest.mark.parametrize(
    "content, intent, role",
    [
        ("你好，今天天氣如何？", "general", RoleRegistry.SUPERVISOR),
        ("幫我寫一個 Python 費氏數列程式", "general", RoleRegistry.SUPERVISOR),
        ("我需要設計一個系統架構圖", "architecture", RoleRegistry.ARCHITECT_STRICT),
        ("幫我畫一個 Mermaid 流程圖", "architecture", RoleRegistry.ARCHITECT_STRICT),
        ("顯示目錄結構", "architecture", RoleRegistry.ARCHITECT_STRICT),
    ],
)
async def test_routing(content, intent, role):
    event = AgentEvent(event_id="e", source=InputSource.API, session_id="s", content=content)
    route = await IntentClassifier().route(event)
    assert (route.intent, route.role) == (intent, role)
