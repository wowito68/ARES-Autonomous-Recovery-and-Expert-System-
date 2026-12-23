"""Agent-loop API: chat runs with live SSE events and confirmations.

This is the new control plane where the local model decides and acts.
The legacy /assistant and /agent routes remain for compatibility.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Annotated, Any, cast

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from ares.agentloop.executor import Executor
from ares.agentloop.loop import AgentLoop
from ares.agentloop.models import AgentEvent, AutonomyMode, ConfirmationRequest
from ares.agentloop.ollama_client import ChatModel, OllamaToolClient
from ares.agentloop.tools import REGISTRY, ToolContext
from ares.config import Settings
from ares.core.problems import AresProblem

router = APIRouter()


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    objective: Annotated[str, Field(min_length=3, max_length=2000)]
    mode: AutonomyMode = AutonomyMode.ASSISTED


class ConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved: bool


class _RunState:
    def __init__(self, run_id: str, objective: str, mode: AutonomyMode) -> None:
        self.id = run_id
        self.objective = objective
        self.mode = mode
        self.status = "running"
        self.answer = ""
        self.events: list[AgentEvent] = []
        self.queue: asyncio.Queue[AgentEvent | None] = asyncio.Queue()
        self.pending_confirmation: ConfirmationRequest | None = None
        self._confirm_future: asyncio.Future[bool] | None = None
        self.task: asyncio.Task[None] | None = None

    async def on_event(self, event: AgentEvent) -> None:
        self.events.append(event)
        await self.queue.put(event)

    async def confirm(self, request: ConfirmationRequest) -> bool:
        self.pending_confirmation = request
        self._confirm_future = asyncio.get_running_loop().create_future()
        try:
            return await asyncio.wait_for(self._confirm_future, timeout=600)
        except TimeoutError:
            return False
        finally:
            self.pending_confirmation = None
            self._confirm_future = None

    def resolve_confirmation(self, approved: bool) -> bool:
        if self._confirm_future is not None and not self._confirm_future.done():
            self._confirm_future.set_result(approved)
            return True
        return False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "objective": self.objective,
            "mode": self.mode.value,
            "status": self.status,
            "answer": self.answer,
            "pending_confirmation": (
                self.pending_confirmation.to_dict() if self.pending_confirmation else None
            ),
            "events": [e.to_dict() for e in self.events],
        }


def _runs(request: Request) -> dict[str, _RunState]:
    runs = getattr(request.app.state, "agent_loop_runs", None)
    if runs is None:
        runs = {}
        request.app.state.agent_loop_runs = runs
    return cast(dict[str, _RunState], runs)


def _model(request: Request) -> ChatModel:
    override = getattr(request.app.state, "agent_loop_model", None)
    if override is not None:
        return cast(ChatModel, override)
    settings = cast(Settings, request.app.state.settings)
    return OllamaToolClient(
        base_url=settings.ai_base_url,
        model=settings.ai_model,
        fallback_model=settings.ai_fallback_model,
        timeout=settings.ai_response_timeout_seconds,
    )


@router.get("/tools", summary="Tool catalog the model can call")
async def list_tools() -> dict[str, Any]:
    return {
        "tools": [
            {
                "name": t.name,
                "description": t.description,
                "risk": int(t.risk),
                "risk_label": t.risk.label,
                "privileged": t.privileged,
            }
            for t in REGISTRY.values()
        ]
    }


@router.post("/runs", summary="Start an agent run (model decides and acts)")
async def start_run(payload: RunRequest, request: Request) -> dict[str, Any]:
    settings = cast(Settings, request.app.state.settings)
    state = _RunState(uuid.uuid4().hex[:16], payload.objective, payload.mode)
    _runs(request)[state.id] = state
    context = ToolContext(executor=Executor(broker_socket=settings.agent_broker_socket))
    loop = AgentLoop(
        model=_model(request),
        context=context,
        mode=payload.mode,
        confirm=state.confirm,
        on_event=state.on_event,
    )

    async def _drive() -> None:
        try:
            result = await loop.run(payload.objective)
            state.answer = result.answer
            state.status = result.stopped_reason
        except Exception as exc:  # never leave a run hanging
            state.answer = f"Error interno del agente: {exc}"
            state.status = "failed"
        finally:
            await state.queue.put(None)

    state.task = asyncio.create_task(_drive())
    return {
        "id": state.id,
        "status": state.status,
        "events_url": f"/api/v1/agent-loop/runs/{state.id}/events",
    }


def _get_run(request: Request, run_id: str) -> _RunState:
    state = _runs(request).get(run_id)
    if state is None:
        raise AresProblem(
            status=404,
            code="AGENT_RUN_NOT_FOUND",
            title="Run not found",
            detail=f"No agent run {run_id}.",
        )
    return state


@router.get("/runs/{run_id}", summary="Run state, answer and events")
async def get_run(run_id: str, request: Request) -> dict[str, Any]:
    return _get_run(request, run_id).to_dict()


@router.get("/runs/{run_id}/events", summary="Live run events (SSE)")
async def run_events(run_id: str, request: Request) -> StreamingResponse:
    state = _get_run(request, run_id)

    async def stream() -> Any:
        sent = 0
        while True:
            while sent < len(state.events):
                event = state.events[sent]
                sent += 1
                yield f"event: {event.type}\ndata: {json.dumps(event.to_dict())}\n\n"
            if state.status != "running":
                break
            try:
                await asyncio.wait_for(state.queue.get(), timeout=15)
            except TimeoutError:
                yield ": keepalive\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream")


@router.post("/runs/{run_id}/confirm", summary="Approve or reject a pending action")
async def confirm_run(run_id: str, payload: ConfirmRequest, request: Request) -> dict[str, Any]:
    state = _get_run(request, run_id)
    resolved = state.resolve_confirmation(payload.approved)
    return {"id": run_id, "resolved": resolved}


@router.post("/runs/{run_id}/cancel", summary="Cancel a running agent run")
async def cancel_run(run_id: str, request: Request) -> dict[str, Any]:
    state = _get_run(request, run_id)
    state.resolve_confirmation(False)
    if state.task is not None and not state.task.done():
        state.task.cancel()
        state.status = "cancelled"
    return {"id": run_id, "status": state.status}


_UI = """<!doctype html>
<html lang="es"><head><meta charset="utf-8"><title>ARES</title>
<style>body{font-family:system-ui;max-width:760px;margin:2rem auto;padding:0 1rem}
#log div{margin:.4rem 0;padding:.5rem .7rem;border-radius:.5rem;background:#f3f4f6}
.tool{background:#eef2ff}.err{background:#fee2e2}.confirm{background:#fef3c7}
input{width:75%;padding:.6rem}button{padding:.6rem 1rem}</style></head>
<body><h1>ARES</h1><p>Cuéntame qué pasa con tu equipo. Observo, decido, actúo y verifico.</p>
<form id="f"><input id="q" autofocus
placeholder="No tengo internet / instálame VLC / libera espacio">
<select id="mode"><option value="assisted">Asistido</option>
<option value="observe">Observar</option><option value="autonomous">Autónomo</option></select>
<button>Enviar</button></form><div id="log"></div>
<script>
const log=document.getElementById('log');let runId=null;
function add(text,cls){const d=document.createElement('div');if(cls)d.className=cls;
d.textContent=text;log.appendChild(d);window.scrollTo(0,document.body.scrollHeight);return d;}
document.getElementById('f').onsubmit=async e=>{e.preventDefault();
const objective=document.getElementById('q').value;add('Tú: '+objective);
const r=await fetch('/api/v1/agent-loop/runs',{method:'POST',
headers:{'Content-Type':'application/json'},
body:JSON.stringify({objective,mode:document.getElementById('mode').value})});
const run=await r.json();runId=run.id;
const es=new EventSource(run.events_url);
es.onmessage=ev=>{const e=JSON.parse(ev.data);handle(e);};
['tool_proposed','tool_result','confirmation_required','run_finished','model_message']
.forEach(t=>es.addEventListener(t,ev=>handle(JSON.parse(ev.data))));
function handle(e){const d=e.data;
if(e.type==='tool_proposed')add('→ '+d.tool+' '+JSON.stringify(d.arguments),'tool');
if(e.type==='tool_result')add((d.ok?'✓ ':'✗ ')+d.summary,d.ok?'tool':'err');
if(e.type==='confirmation_required'){const box=add(
'⚠ Confirmación (riesgo '+d.risk_label+'): '+d.summary+' '+JSON.stringify(d.arguments),'confirm');
const yes=document.createElement('button');yes.textContent='Aprobar';
const no=document.createElement('button');no.textContent='Rechazar';
yes.onclick=()=>confirm(true,box);no.onclick=()=>confirm(false,box);
box.append(yes,no);}
if(e.type==='run_finished'){add('ARES: '+d.answer);es.close();}}
async function confirm(approved,box){box.querySelectorAll('button').forEach(b=>b.disabled=true);
await fetch('/api/v1/agent-loop/runs/'+runId+'/confirm',{method:'POST',
headers:{'Content-Type':'application/json'},body:JSON.stringify({approved})});}};
</script></body></html>"""


@router.get("/ui", response_class=HTMLResponse, summary="Minimal live chat UI")
async def ui() -> HTMLResponse:
    return HTMLResponse(_UI)
