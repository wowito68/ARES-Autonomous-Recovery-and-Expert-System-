# ruff: noqa: ASYNC109  # intentional: bounded local filesystem ops / timeout API
"""API tests for agent-loop runs, SSE events and confirmations."""

from __future__ import annotations

import asyncio

from fastapi import FastAPI
from httpx import AsyncClient

from ares.agentloop.fake import ScriptedModel, answer, call


async def _wait_status(client: AsyncClient, run_id: str, timeout: float = 5.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        response = await client.get(f"/api/v1/agent-loop/runs/{run_id}")
        data = response.json()
        if data["status"] != "running":
            return data
        await asyncio.sleep(0.02)
    raise AssertionError("run did not finish")


async def test_tools_catalog_endpoint(client: AsyncClient) -> None:
    response = await client.get("/api/v1/agent-loop/tools")
    assert response.status_code == 200
    names = {t["name"] for t in response.json()["tools"]}
    assert {"network.status", "package.install", "audio.unmute"} <= names


async def test_run_with_fake_model_and_sse(app: FastAPI, client: AsyncClient) -> None:
    app.state.agent_loop_model = ScriptedModel(
        [
            call("system_info"),
            answer("Tu equipo está bien."),
        ]
    )
    response = await client.post(
        "/api/v1/agent-loop/runs", json={"objective": "¿Cómo está mi equipo?", "mode": "observe"}
    )
    assert response.status_code == 200
    run_id = response.json()["id"]
    data = await _wait_status(client, run_id)
    assert data["status"] == "completed"
    assert data["answer"] == "Tu equipo está bien."
    assert any(e["type"] == "tool_result" for e in data["events"])

    events = await client.get(f"/api/v1/agent-loop/runs/{run_id}/events")
    assert events.status_code == 200
    assert "tool_result" in events.text
    assert "run_finished" in events.text


async def test_confirmation_flow(app: FastAPI, client: AsyncClient) -> None:
    # package.install is R2: must wait for confirmation. Reject it so no
    # real package operation happens in the test environment.
    app.state.agent_loop_model = ScriptedModel(
        [
            call("package_install", package="vlc"),
            answer("Entendido, no instalo nada."),
        ]
    )
    response = await client.post(
        "/api/v1/agent-loop/runs", json={"objective": "Instálame VLC", "mode": "assisted"}
    )
    run_id = response.json()["id"]
    for _ in range(200):
        data = (await client.get(f"/api/v1/agent-loop/runs/{run_id}")).json()
        if data["pending_confirmation"]:
            break
        await asyncio.sleep(0.02)
    assert data["pending_confirmation"]["tool"] == "package.install"
    confirm = await client.post(
        f"/api/v1/agent-loop/runs/{run_id}/confirm", json={"approved": False}
    )
    assert confirm.json()["resolved"] is True
    data = await _wait_status(client, run_id)
    assert data["status"] == "completed"


async def test_ui_served(client: AsyncClient) -> None:
    response = await client.get("/api/v1/agent-loop/ui")
    assert response.status_code == 200
    assert "ARES" in response.text
