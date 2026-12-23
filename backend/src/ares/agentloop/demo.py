"""Offline end-to-end demo: the 5 MVP cases against a simulated machine.

Uses the scripted fake model (the decisions a competent local model should
make) driving the real loop, policy and tools against FakeSystemRunner.
This proves the machinery; the same loop runs against Ollama + qwen3 on a
real Debian/Ubuntu install.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from ares.agentloop.executor import Executor
from ares.agentloop.fake import FakeSystemRunner, ScriptedModel, answer, call
from ares.agentloop.loop import AgentLoop
from ares.agentloop.models import AutonomyMode, ConfirmationRequest
from ares.agentloop.tools import ToolContext


async def _approve_all(_request: ConfirmationRequest) -> bool:
    return True


def _loop(model: ScriptedModel, runner: FakeSystemRunner, home: Path) -> AgentLoop:
    context = ToolContext(
        executor=Executor(runner=runner),
        home=home,
        state_dir=home / ".local" / "state" / "ares",
    )
    return AgentLoop(model=model, context=context, mode=AutonomyMode.ASSISTED, confirm=_approve_all)


async def run_demo() -> list[dict[str, Any]]:
    """Run the five MVP cases; return per-case evidence dicts."""

    cases: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="ares-demo-") as tmp:
        home = Path(tmp)
        (home / ".cache" / "demoapp").mkdir(parents=True)
        (home / ".cache" / "demoapp" / "blob.bin").write_bytes(b"x" * 2_000_000)
        (home / ".local" / "share" / "Trash").mkdir(parents=True)
        (home / ".local" / "share" / "Trash" / "old.iso").write_bytes(b"y" * 3_000_000)

        # 1. Sin internet: NetworkManager caído -> diagnosticar y reiniciar.
        runner = FakeSystemRunner()
        model = ScriptedModel(
            [
                call("network_status"),
                call("service_status", unit="NetworkManager.service"),
                call("network_restart"),
                call("network_status"),
                answer(
                    "No tenías internet porque NetworkManager estaba detenido. "
                    "Lo reinicié y verifiqué que el gateway responde."
                ),
            ]
        )
        result = await _loop(model, runner, home).run("No tengo internet")
        cases.append(
            {
                "case": "sin_internet",
                "ok": runner.network_up,
                "answer": result.answer,
                "tools": [r.tool for r in result.tool_results],
            }
        )

        # 2. Instalar un programa.
        runner = FakeSystemRunner()
        runner.network_up = True
        model = ScriptedModel(
            [
                call("package_info", package="vlc"),
                call("package_install", package="vlc"),
                call("package_info", package="vlc"),
                answer("VLC quedó instalado y verificado con dpkg."),
            ]
        )
        result = await _loop(model, runner, home).run("Instálame VLC")
        cases.append(
            {
                "case": "instalar_programa",
                "ok": "vlc" in runner.installed,
                "answer": result.answer,
                "tools": [r.tool for r in result.tool_results],
            }
        )

        # 3. Liberar espacio (caché + papelera de la lista segura).
        runner = FakeSystemRunner()
        model = ScriptedModel(
            [
                call("files_cleanup_candidates"),
                call(
                    "files_delete",
                    paths=[
                        str(home / ".cache" / "demoapp"),
                        str(home / ".local" / "share" / "Trash" / "old.iso"),
                    ],
                ),
                call("files_disk_usage"),
                answer("Liberé el espacio de la caché y la papelera que aprobaste."),
            ]
        )
        result = await _loop(model, runner, home).run("Libera espacio en disco")
        freed = (
            not (home / ".cache" / "demoapp" / "blob.bin").exists()
            and not (home / ".local" / "share" / "Trash" / "old.iso").exists()
        )
        cases.append(
            {
                "case": "liberar_espacio",
                "ok": freed,
                "answer": result.answer,
                "tools": [r.tool for r in result.tool_results],
            }
        )

        # 4. Servicio caído.
        runner = FakeSystemRunner()
        model = ScriptedModel(
            [
                call("service_list_failed"),
                call("service_logs", unit="cups.service"),
                call("service_restart", unit="cups.service"),
                call("service_status", unit="cups.service"),
                answer("CUPS estaba fallido; revisé su log, lo reinicié y quedó activo."),
            ]
        )
        result = await _loop(model, runner, home).run("No puedo imprimir")
        cases.append(
            {
                "case": "servicio_caido",
                "ok": runner.services["cups.service"] == "active",
                "answer": result.answer,
                "tools": [r.tool for r in result.tool_results],
            }
        )

        # 5. Audio silenciado.
        runner = FakeSystemRunner()
        model = ScriptedModel(
            [
                call("audio_status"),
                call("audio_unmute"),
                call("audio_set_volume", percent=60),
                call("audio_status"),
                answer("La salida estaba silenciada; quité el mute y dejé el volumen al 60%."),
            ]
        )
        result = await _loop(model, runner, home).run("El audio no suena")
        cases.append(
            {
                "case": "audio",
                "ok": not runner.audio_muted and runner.audio_volume == 60,
                "answer": result.answer,
                "tools": [r.tool for r in result.tool_results],
            }
        )
    return cases
