import uuid
from dataclasses import asdict
from typing import Annotated, Optional
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

from src.config import settings
from src.core.events import AgentEvent, AgentResponse, InputSource
from src.perception.gateway import UnifiedGateway
from src.tools.registry import ToolRegistry
from src.tools.toolbox import OpenToolbox, Toolbox


def _refuse_other_sites(origin: Annotated[Optional[str], Header()] = None) -> None:
    """Any page open in the user's browser can send requests to localhost, but it cannot hide its origin."""
    if origin is not None and urlsplit(origin).hostname not in settings.api_allowed_hosts:
        raise HTTPException(status_code=403, detail="Requests from other web sites are not allowed")


app = FastAPI(title="AI Agent API", dependencies=[Depends(_refuse_other_sites)])
# Without this check a web site could point its own name at 127.0.0.1 and read the answers
app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.api_allowed_hosts)


class ChatRequest(BaseModel):
    content: str
    session_id: Optional[str] = None


def set_dependencies(gateway: UnifiedGateway, tool_registry: ToolRegistry, toolbox: Toolbox) -> None:
    """Called once from the lifespan in main.py."""
    app.state.gateway = gateway
    app.state.tool_registry = tool_registry
    app.state.toolbox = toolbox


def _dependency(name: str):
    dependency = getattr(app.state, name, None)
    if dependency is None:
        raise HTTPException(status_code=503, detail=f"{name} not initialized")
    return dependency


async def _open_toolbox() -> OpenToolbox:
    return await _dependency("toolbox").open(None)


@app.get("/health")
async def health_check():
    return {"status": "ok"}


@app.post("/chat", response_model=AgentResponse)
async def chat(request: ChatRequest):
    """Send metadata.session_id back as session_id to continue the same conversation."""
    event = AgentEvent(
        event_id=str(uuid.uuid4()),
        source=InputSource.API,
        session_id=request.session_id or str(uuid.uuid4()),
        content=request.content,
    )
    return await _dependency("gateway").process(event)


@app.get("/skills")
async def list_skills():
    """List every tool the assistant can use right now, with its parameter schema."""
    toolbox = await _open_toolbox()
    return {
        "total": len(toolbox.specs),
        "skills": [asdict(spec) for spec in toolbox.specs],
        "unavailable_sources": toolbox.unavailable,
    }


@app.post("/skills/reload")
async def reload_skills():
    """Load the in-process tool modules again. MCP tools are always read live."""
    return {
        "status": "success",
        "message": "Skills reloaded successfully",
        "data": await _dependency("tool_registry").refresh(),
    }


@app.get("/skills/{name}")
async def get_skill_details(name: str):
    for spec in (await _open_toolbox()).specs:
        if spec.name == name:
            return asdict(spec)
    raise HTTPException(status_code=404, detail=f"Skill '{name}' not found")


# Kept for existing callers of the old path
@app.post("/system/tools/refresh")
async def refresh_tools():
    return await reload_skills()
