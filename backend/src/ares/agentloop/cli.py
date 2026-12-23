"""ares-agent CLI: chat with the agent and watch it act, live."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from ares.agentloop.demo import run_demo
from ares.agentloop.executor import Executor
from ares.agentloop.loop import AgentLoop
from ares.agentloop.models import AgentEvent, AutonomyMode, ConfirmationRequest
from ares.agentloop.ollama_client import OllamaToolClient
from ares.agentloop.setup import config_value, main_doctor, main_setup
from ares.agentloop.tools import ToolContext


def _print_event(event: AgentEvent) -> None:
    data = event.data
    if event.type == "tool_proposed":
        print(
            f"  → {data['tool']} {json.dumps(data['arguments'], ensure_ascii=False)}"
            f"  [riesgo {data['risk']}, {data['decision']}]"
        )
    elif event.type == "tool_result":
        mark = "✓" if data["ok"] else "✗"
        print(f"  {mark} {data['summary']}")
    elif event.type == "model_message" and data.get("content"):
        print(f"ARES: {data['content']}")


async def _confirm_cli(request: ConfirmationRequest) -> bool:
    print(f"\n⚠ Confirmación (riesgo {request.risk.label}): {request.summary}")
    print(f"   {request.tool} {json.dumps(request.arguments, ensure_ascii=False)}")
    if request.preview:
        print(f"   Vista previa: {json.dumps(request.preview, ensure_ascii=False)[:600]}")
    if request.reversible:
        print(f"   Reversible: {request.reversible}")
    try:
        reply = await asyncio.to_thread(input, "¿Aprobar? [s/N] ")
    except EOFError:
        return False
    return reply.strip().lower() in {"s", "si", "sí", "y", "yes"}


async def _chat(objective: str, mode: AutonomyMode, *, yes: bool) -> int:
    model = OllamaToolClient(
        base_url=config_value("ARES_AI_BASE_URL", "http://127.0.0.1:11434"),
        model=config_value("ARES_AI_MODEL", "qwen3:8b"),
        fallback_model=config_value("ARES_AI_FALLBACK_MODEL", "qwen3:4b"),
        num_ctx=int(config_value("ARES_AI_NUM_CTX", "8192")),
    )
    context = ToolContext(
        executor=Executor(
            broker_socket=Path(config_value("ARES_BROKER_SOCKET", "/run/ares/broker.sock"))
        )
    )

    async def on_event(event: AgentEvent) -> None:
        _print_event(event)

    loop = AgentLoop(
        model=model,
        context=context,
        mode=mode,
        confirm=(lambda _r: _approve()) if yes else _confirm_cli,
        on_event=on_event,
    )
    result = await loop.run(objective)
    print(f"\nARES: {result.answer}")
    print(
        f"[{result.steps} pasos · {len(result.tool_results)} herramientas · "
        f"{result.stopped_reason}]"
    )
    return 0 if result.stopped_reason in {"completed", "repeated_call"} else 1


async def _chat_interactive(mode: AutonomyMode, *, yes: bool) -> int:
    print("ARES — cuéntame qué le pasa a tu equipo. Ejemplos:")
    print('  "No tengo internet" · "Instálame VLC" · "Libera espacio"')
    print("Escribe 'salir' para terminar.\n")
    while True:
        try:
            objective = (await asyncio.to_thread(input, "Tú: ")).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if objective.lower() in {"salir", "exit", "quit"}:
            return 0
        if objective:
            await _chat(objective, mode, yes=yes)
            print()


async def _approve() -> bool:
    return True


async def _demo() -> int:
    cases = await run_demo()
    all_ok = True
    for case in cases:
        mark = "✓" if case["ok"] else "✗"
        all_ok = all_ok and bool(case["ok"])
        print(f"{mark} {case['case']}: {case['answer']}")
        print(f"    herramientas: {', '.join(case['tools'])}")
    print("DEMO OK: los 5 casos pasan." if all_ok else "DEMO CON FALLOS.")
    return 0 if all_ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ares-agent", description="ARES: agente local que decide y actúa"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    chat = sub.add_parser("chat", help="Pide algo en lenguaje natural")
    chat.add_argument("objective", nargs="*", help="Sin texto: chat interactivo")
    chat.add_argument(
        "--mode",
        choices=[m.value for m in AutonomyMode],
        default=config_value("ARES_AGENT_MODE", AutonomyMode.ASSISTED.value),
        help="Modo de autonomía (defecto: el de `ares setup`, assisted)",
    )
    chat.add_argument(
        "--yes",
        action="store_true",
        help="Aprueba confirmaciones sin preguntar (úsalo con cuidado)",
    )
    sub.add_parser("demo", help="Corre los 5 casos del MVP contra un sistema simulado")
    setup = sub.add_parser("setup", help="Configura ARES según tu hardware (guiado)")
    setup.add_argument("--dry-run", action="store_true", help="Muestra el plan sin cambiar nada")
    setup.add_argument("--yes", action="store_true", help="Acepta las confirmaciones")
    setup.add_argument("--check", action="store_true", help="Solo diagnóstico")
    setup.add_argument("--model", help="Forzar un modelo (p. ej. qwen3:4b)")
    setup.add_argument("--skip-broker", action="store_true", help="No habilitar el broker")
    setup.add_argument("--firstboot", action="store_true", help="Primer arranque USB, sin red")
    sub.add_parser("doctor", help="Diagnóstico sin cambiar nada")
    broker = sub.add_parser("broker", help="Corre el broker privilegiado (root, systemd)")
    broker.add_argument("--socket", default="/run/ares/broker.sock")
    broker.add_argument("--allow-uid", type=int, action="append", default=[])
    args = parser.parse_args(argv)

    if args.command == "setup":
        forwarded = []
        if args.dry_run:
            forwarded.append("--dry-run")
        if args.yes:
            forwarded.append("--yes")
        if args.check:
            forwarded.append("--check")
        if args.model:
            forwarded += ["--model", args.model]
        if args.skip_broker:
            forwarded.append("--skip-broker")
        if args.firstboot:
            forwarded.append("--firstboot")
        return main_setup(forwarded)
    if args.command == "doctor":
        return main_doctor([])
    if args.command == "demo":
        return asyncio.run(_demo())
    if args.command == "broker":
        from ares.agentloop.broker import serve

        allowed = set(args.allow_uid) or None
        asyncio.run(serve(Path(args.socket), allowed_uids=allowed))
        return 0
    mode = AutonomyMode(args.mode)
    if args.objective:
        return asyncio.run(_chat(" ".join(args.objective), mode, yes=args.yes))
    return asyncio.run(_chat_interactive(mode, yes=args.yes))


if __name__ == "__main__":
    sys.exit(main())
