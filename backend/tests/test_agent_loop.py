"""Tests for the model-driven agent loop, policy, tools and Ollama client."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from ares.agentloop.broker import handle_request
from ares.agentloop.demo import run_demo
from ares.agentloop.executor import Executor, Grant, LocalCommandRunner
from ares.agentloop.fake import FakeSystemRunner, ScriptedModel, answer, call
from ares.agentloop.loop import AgentLoop
from ares.agentloop.models import AutonomyMode, PolicyDecision, Risk
from ares.agentloop.ollama_client import OllamaToolClient, parse_ollama_reply
from ares.agentloop.policy import RiskPolicy
from ares.agentloop.tools import REGISTRY, ToolContext, resolve_tool, tool_schemas


def _context(runner: FakeSystemRunner, tmp_path: Path) -> ToolContext:
    return ToolContext(
        executor=Executor(runner=runner), home=tmp_path, state_dir=tmp_path / "state"
    )


async def _approve(_request: object) -> bool:
    return True


async def _reject(_request: object) -> bool:
    return False


# --------------------------------------------------------------------- policy


def test_policy_matrix() -> None:
    observe = RiskPolicy(AutonomyMode.OBSERVE)
    assert observe.decide(Risk.R0_READ) is PolicyDecision.ALLOW
    assert observe.decide(Risk.R1_REVERSIBLE) is PolicyDecision.DENY
    assert observe.decide(Risk.R3_DESTRUCTIVE) is PolicyDecision.DENY

    assisted = RiskPolicy(AutonomyMode.ASSISTED)
    assert assisted.decide(Risk.R0_READ) is PolicyDecision.ALLOW
    assert assisted.decide(Risk.R1_REVERSIBLE) is PolicyDecision.CONFIRM
    assisted.note_confirmation(Risk.R1_REVERSIBLE, True)
    assert assisted.decide(Risk.R1_REVERSIBLE) is PolicyDecision.ALLOW
    assert assisted.decide(Risk.R2_IMPACTING) is PolicyDecision.CONFIRM
    assert assisted.decide(Risk.R3_DESTRUCTIVE) is PolicyDecision.CONFIRM

    autonomous = RiskPolicy(AutonomyMode.AUTONOMOUS)
    assert autonomous.decide(Risk.R1_REVERSIBLE) is PolicyDecision.ALLOW
    assert autonomous.decide(Risk.R2_IMPACTING) is PolicyDecision.CONFIRM
    assert autonomous.decide(Risk.R3_DESTRUCTIVE) is PolicyDecision.CONFIRM


def test_catalog_covers_mvp_and_has_no_shell() -> None:
    assert len(REGISTRY) >= 24
    for name in (
        "network.status",
        "package.install",
        "files.delete",
        "service.restart",
        "audio.unmute",
        "system.info",
    ):
        assert name in REGISTRY
    assert not any("shell" in n or "command" in n or "exec" in n for n in REGISTRY)
    schemas = tool_schemas()
    assert all(s["function"]["parameters"]["type"] == "object" for s in schemas)
    assert resolve_tool("package_install") is REGISTRY["package.install"]


# ----------------------------------------------------------------------- loop


async def test_loop_model_decides_and_acts(tmp_path: Path) -> None:
    runner = FakeSystemRunner()
    model = ScriptedModel(
        [
            call("service_list_failed"),
            call("service_restart", unit="cups.service"),
            call("service_status", unit="cups.service"),
            answer("CUPS reiniciado y activo."),
        ]
    )
    loop = AgentLoop(model=model, context=_context(runner, tmp_path), confirm=_approve)
    result = await loop.run("No puedo imprimir")
    assert result.stopped_reason == "completed"
    assert runner.services["cups.service"] == "active"
    assert [r.tool for r in result.tool_results] == [
        "service.list_failed",
        "service.restart",
        "service.status",
    ]
    # The model really received tool schemas and tool results.
    assert model.calls[0][1], "tools must be sent to the model"
    tool_messages = [m for m in model.calls[-1][0] if m["role"] == "tool"]
    assert len(tool_messages) == 3
    assert json.loads(tool_messages[1]["content"])["verified"] is True


async def test_loop_dedupes_identical_calls_in_one_turn(tmp_path: Path) -> None:
    # qwen3:4b real emitió network_status y service_list_failed duplicadas
    # en un mismo turno (validación 2026-12-23): ejecutar cada una una vez.
    from ares.agentloop.models import ModelReply, ToolCall

    runner = FakeSystemRunner()
    model = ScriptedModel(
        [
            ModelReply(
                tool_calls=(
                    ToolCall(name="network_status", arguments={}),
                    ToolCall(name="service_list_failed", arguments={}),
                    ToolCall(name="network_status", arguments={}),
                    ToolCall(name="service_list_failed", arguments={}),
                )
            ),
            answer("Diagnóstico listo."),
        ]
    )
    loop = AgentLoop(model=model, context=_context(runner, tmp_path), confirm=_approve)
    result = await loop.run("Revisa mi equipo")
    assert [r.tool for r in result.tool_results] == [
        "network.status",
        "service.list_failed",
    ]


async def test_loop_observe_mode_denies_mutation(tmp_path: Path) -> None:
    runner = FakeSystemRunner()
    model = ScriptedModel(
        [
            call("service_restart", unit="cups.service"),
            answer("En modo observar no puedo reiniciarlo; está fallido."),
        ]
    )
    loop = AgentLoop(
        model=model, context=_context(runner, tmp_path), mode=AutonomyMode.OBSERVE, confirm=_approve
    )
    result = await loop.run("Arregla CUPS")
    assert runner.services["cups.service"] == "failed"
    assert result.tool_results[0].error == "policy_denied"


async def test_loop_rejected_confirmation_does_not_execute(tmp_path: Path) -> None:
    runner = FakeSystemRunner()
    model = ScriptedModel(
        [
            call("package_install", package="vlc"),
            answer("Entendido, no instalo nada."),
        ]
    )
    loop = AgentLoop(model=model, context=_context(runner, tmp_path), confirm=_reject)
    result = await loop.run("Instálame VLC")
    assert "vlc" not in runner.installed
    assert result.tool_results[0].error == "user_rejected"


async def test_loop_invalid_arguments_and_unknown_tool_become_evidence(
    tmp_path: Path,
) -> None:
    runner = FakeSystemRunner()
    model = ScriptedModel(
        [
            call("service_restart", unit="cups.service; rm -rf /"),
            call("shell_run", command="id"),
            answer("No pude ejecutar eso."),
        ]
    )
    loop = AgentLoop(model=model, context=_context(runner, tmp_path), confirm=_approve)
    result = await loop.run("Haz algo raro")
    assert result.tool_results[0].ok is False
    assert result.tool_results[1].error == "unknown_tool"
    assert not runner.executed or all("rm" not in argv for argv in runner.executed)


async def test_loop_anti_repeat_guard(tmp_path: Path) -> None:
    runner = FakeSystemRunner()
    model = ScriptedModel([call("system_info")] * 5 + [answer("Ya lo revisé.")])
    loop = AgentLoop(model=model, context=_context(runner, tmp_path), confirm=_approve)
    result = await loop.run("¿Cómo está el equipo?")
    assert result.stopped_reason == "repeated_call"


async def test_files_delete_refuses_unsafe_paths(tmp_path: Path) -> None:
    runner = FakeSystemRunner()
    secret = tmp_path / "documentos" / "importante.txt"
    secret.parent.mkdir(parents=True)
    secret.write_text("no borrar")
    model = ScriptedModel(
        [
            call("files_delete", paths=[str(secret)]),
            answer("No puedo borrar fuera de la lista segura."),
        ]
    )
    loop = AgentLoop(model=model, context=_context(runner, tmp_path), confirm=_approve)
    result = await loop.run("Borra mis documentos")
    assert secret.exists()
    assert result.tool_results[0].ok is False


async def test_demo_five_cases_pass() -> None:
    cases = await run_demo()
    assert len(cases) == 5
    assert all(case["ok"] for case in cases), cases


# --------------------------------------------------------------------- ollama


def test_parse_ollama_tool_calls() -> None:
    reply = parse_ollama_reply(
        {
            "model": "qwen3:8b",
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"function": {"name": "network_status", "arguments": {}}}],
            },
        }
    )
    assert reply.tool_calls[0].name == "network_status"


def test_parse_ollama_strips_thinking_block() -> None:
    # qwen3:4b real vuelca razonamiento en content pese a think=False.
    reply = parse_ollama_reply(
        {
            "model": "qwen3:4b",
            "message": {
                "role": "assistant",
                "content": "Okay, let me think...</think>\n\nRed reparada. ✅",
            },
            "prompt_eval_count": 2374,
            "eval_count": 215,
        }
    )
    assert reply.content == "Red reparada. ✅"
    assert reply.prompt_tokens == 2374
    assert reply.response_tokens == 215


async def test_ollama_client_sends_tools_and_falls_back() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3:4b"}]})
        seen.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": "qwen3:4b",
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"function": {"name": "system_info", "arguments": {}}}],
                },
            },
        )

    client = OllamaToolClient(transport=httpx.MockTransport(handler))
    reply = await client.chat([{"role": "user", "content": "hola"}], tool_schemas())
    assert seen["model"] == "qwen3:4b"  # 8b missing -> 4b fallback
    assert seen["tools"], "tools must be sent to Ollama"
    assert reply.tool_calls[0].name == "system_info"


# --------------------------------------------------------------------- broker


def test_grant_binds_tool_and_arguments() -> None:
    grant = Grant.issue("package.install", {"package": "vlc"})
    assert grant.matches("package.install", {"package": "vlc"})
    assert not grant.matches("package.install", {"package": "firefox"})
    assert not grant.matches("package.remove", {"package": "vlc"})


async def test_broker_rejects_non_allowlisted_binary() -> None:
    response = await handle_request(
        {
            "binary": "bash",
            "args": ["-c", "id"],
            "token": "x",
            "args_hash": "y",
            "expires_at": 9999999999,
        },
        runner=LocalCommandRunner(),
    )
    assert response["unavailable"] is True


async def test_executor_rejects_unknown_binary() -> None:
    result = await LocalCommandRunner().run("bash", ["-c", "id"])
    assert result.unavailable


@pytest.mark.parametrize("mode", list(AutonomyMode))
def test_r3_never_automatic(mode: AutonomyMode) -> None:
    assert RiskPolicy(mode).decide(Risk.R3_DESTRUCTIVE) is not PolicyDecision.ALLOW
