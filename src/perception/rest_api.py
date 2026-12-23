import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Optional
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from src.config import settings
from src.core.events import AgentEvent, AgentResponse, InputSource
from src.evolution.store import ToolStore
from src.evolution.workshop import Workshop
from src.memory.conversations import ConversationStore
from src.perception.gateway import UnifiedGateway
from src.perception.turn_view import describe_turn
from src.tools.registry import ToolRegistry
from src.tools.toolbox import OpenToolbox, Toolbox
from src.utils.recent_logs import RecentLogs

_INSPECTOR_PAGE = Path(__file__).with_name("inspector.html")
# The page shows text from web pages and the model, so it may load nothing and talk to nobody else
_INSPECTOR_POLICY = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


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


class Answer(BaseModel):
    """Either the position of an option, beginning at 0, or words."""
    code: str
    option: Optional[int] = None
    text: Optional[str] = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _has_one(self):
        if (self.option is None) == (self.text is None):
            raise ValueError("Give either option or text")
        return self


def set_dependencies(
    gateway: UnifiedGateway,
    tool_registry: ToolRegistry,
    toolbox: Toolbox,
    conversations: ConversationStore,
    recent_logs: RecentLogs,
    workshop: Optional[Workshop] = None,
    tool_store: Optional[ToolStore] = None,
) -> None:
    """Called once from the lifespan in main.py."""
    app.state.gateway = gateway
    app.state.tool_registry = tool_registry
    app.state.toolbox = toolbox
    app.state.conversations = conversations
    app.state.recent_logs = recent_logs
    app.state.workshop = workshop
    app.state.tool_store = tool_store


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


@app.get("/turns")
async def list_turns(limit: Annotated[int, Query(ge=1, le=500)] = 100):
    """What was said and what every step did, newest first. Turns that failed are included."""
    return {"turns": [describe_turn(turn) for turn in await _dependency("conversations").all_turns(limit)]}


@app.get("/logs")
def list_logs(after: Annotated[int, Query(ge=0)] = 0):
    """The log of this run, oldest first. Numbers begin again at 1 when ``started`` changes."""
    logs = _dependency("recent_logs")
    return {"started": logs.started, "logs": logs.entries(after)}


@app.get("/inspect", response_class=HTMLResponse)
async def inspect():
    """A page that shows /turns and /logs."""
    return HTMLResponse(_INSPECTOR_PAGE.read_text("utf-8"), headers={"Content-Security-Policy": _INSPECTOR_POLICY})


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


@app.get("/self-made-tools")
def list_self_made_tools():
    """The versions, how the latest ones were made, and the questions that wait for an answer."""
    store = _dependency("tool_store")
    return {"tools": store.overview(), "jobs": store.recent_jobs(20), "questions": _dependency("workshop").pending_questions()}


@app.post("/self-made-tools/answers")
async def answer_question(answer: Answer):
    """Words can explain or change something. Only an option can approve."""
    workshop = _dependency("workshop")
    if answer.option is None:
        return {"message": await workshop.answer_in_words(answer.code, answer.text, None, None)}
    return {"message": await workshop.answer(answer.code, answer.option, None, None)}


# Kept for existing callers of the old path
@app.post("/system/tools/refresh")
async def refresh_tools():
    return await reload_skills()
