"""``ares setup`` / ``ares doctor``: onboarding para uso general.

Detecta distro y hardware, elige el modelo Qwen3 adecuado, verifica o
instala Ollama (siempre con confirmación antes de tocar el sistema o la
red, salvo ``--yes``), descarga el modelo, comprueba que sabe llamar
herramientas y deja la configuración escrita. ``--dry-run`` y ``doctor``
no mutan nada.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

OLLAMA_BASE_URL = "http://127.0.0.1:11434"
OLLAMA_INSTALL_URL = "https://ollama.com/install.sh"
BROKER_SOCKET = Path("/run/ares/broker.sock")
SYSTEM_CONFIG = Path("/etc/ares/ares.env")
BROKER_ENV = Path("/etc/ares/broker.env")

# Tamaños aproximados de descarga (GB) para avisar antes de bajar.
MODEL_SIZES_GB = {"qwen3:8b": 5.2, "qwen3:4b": 2.5, "qwen3:1.7b": 1.4}

Runner = Callable[[list[str]], int]
Confirm = Callable[[str], bool]
Out = Callable[[str], None]


# --------------------------------------------------------------------- datos


@dataclass(frozen=True)
class Distro:
    id: str
    name: str
    version_id: str
    supported: bool
    note: str


@dataclass(frozen=True)
class Hardware:
    ram_gb: float
    cpu_count: int
    cpu_model: str
    disk_free_gb: float
    gpu_name: str | None = None
    vram_gb: float | None = None


@dataclass(frozen=True)
class ModelChoice:
    model: str
    tier: str
    read_only: bool
    reason: str

    @property
    def download_gb(self) -> float:
        return MODEL_SIZES_GB.get(self.model, 0.0)


@dataclass
class Check:
    name: str
    status: str  # ok | warn | fail
    detail: str


# ----------------------------------------------------------------- detección


def parse_os_release(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        if "=" not in line or line.startswith("#"):
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _version_tuple(version: str) -> tuple[int, ...]:
    parts = re.findall(r"\d+", version)
    return tuple(int(p) for p in parts[:2]) or (0,)


def distro_from_os_release(values: Mapping[str, str]) -> Distro:
    distro_id = values.get("ID", "desconocida").lower()
    name = values.get("PRETTY_NAME") or values.get("NAME") or distro_id
    version = values.get("VERSION_ID", "")
    id_like = values.get("ID_LIKE", "").lower()
    if distro_id == "debian":
        supported = _version_tuple(version) >= (12,)
        note = "Debian es la plataforma de referencia de ARES." if supported else (
            "Debian anterior a 12: actualiza para tener soporte completo."
        )
    elif distro_id == "ubuntu":
        supported = _version_tuple(version) >= (24, 4)
        note = "Ubuntu LTS es objetivo de consumo de ARES." if supported else (
            "Ubuntu anterior a 24.04 LTS: puede funcionar, sin garantía."
        )
    elif "debian" in id_like or "ubuntu" in id_like:
        supported = False
        note = "Derivada de Debian/Ubuntu: probable que funcione, sin garantía."
    else:
        supported = False
        note = "Distro no soportada todavía (MVP: Debian 13 / Ubuntu LTS)."
    return Distro(id=distro_id, name=name, version_id=version, supported=supported, note=note)


def detect_distro(os_release: Path = Path("/etc/os-release")) -> Distro:
    try:
        return distro_from_os_release(parse_os_release(os_release.read_text()))
    except OSError:
        return Distro("desconocida", "desconocida", "", False, "No se pudo leer /etc/os-release.")


def parse_meminfo(text: str) -> float:
    """RAM total en GB (GiB) desde /proc/meminfo."""
    for line in text.splitlines():
        if line.startswith("MemTotal:"):
            kb = int(re.findall(r"\d+", line)[0])
            return kb / 1024 / 1024
    return 0.0


def parse_cpuinfo(text: str) -> str:
    for line in text.splitlines():
        if line.startswith("model name"):
            return line.partition(":")[2].strip()
    return platform.processor() or "CPU desconocida"


def parse_nvidia_smi(text: str) -> tuple[str, float] | None:
    """Salida de ``nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits``."""
    for line in text.splitlines():
        if "," not in line:
            continue
        name, _, mib = line.rpartition(",")
        try:
            return name.strip(), int(mib.strip()) / 1024
        except ValueError:
            continue
    return None


def parse_rocm_smi(text: str) -> tuple[str, float] | None:
    match = re.search(r"VRAM Total Memory \(B\):\s*(\d+)", text)
    if not match:
        return None
    name_match = re.search(r"Card series:\s*(.+)", text)
    name = name_match.group(1).strip() if name_match else "GPU AMD"
    return name, int(match.group(1)) / 1024**3


def _run_capture(argv: list[str]) -> str | None:
    try:
        result = subprocess.run(  # noqa: S603 - argv fijo, sin shell
            argv, capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def detect_gpu(
    capture: Callable[[list[str]], str | None] = _run_capture,
) -> tuple[str, float] | None:
    if shutil.which("nvidia-smi"):
        out = capture(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"]
        )
        if out and (parsed := parse_nvidia_smi(out)):
            return parsed
    if shutil.which("rocm-smi"):
        out = capture(["rocm-smi", "--showmeminfo", "vram", "--showproductname"])
        if out and (parsed := parse_rocm_smi(out)):
            return parsed
    return None


def detect_hardware(
    *,
    meminfo: Path = Path("/proc/meminfo"),
    cpuinfo: Path = Path("/proc/cpuinfo"),
    disk_path: Path | None = None,
    capture: Callable[[list[str]], str | None] = _run_capture,
) -> Hardware:
    try:
        ram_gb = parse_meminfo(meminfo.read_text())
    except OSError:
        ram_gb = 0.0
    try:
        cpu_model = parse_cpuinfo(cpuinfo.read_text())
    except OSError:
        cpu_model = platform.processor() or "CPU desconocida"
    try:
        disk_free_gb = shutil.disk_usage(disk_path or Path.home()).free / 1024**3
    except OSError:
        disk_free_gb = 0.0
    gpu = detect_gpu(capture)
    return Hardware(
        ram_gb=ram_gb,
        cpu_count=os.cpu_count() or 1,
        cpu_model=cpu_model,
        disk_free_gb=disk_free_gb,
        gpu_name=gpu[0] if gpu else None,
        vram_gb=gpu[1] if gpu else None,
    )


def select_model(hardware: Hardware) -> ModelChoice:
    """Regla del blueprint: 8b por defecto, 4b ligero, <8 GB solo lectura."""
    if hardware.ram_gb >= 16 or (hardware.vram_gb or 0) >= 8:
        return ModelChoice(
            "qwen3:8b", "por defecto", False,
            "RAM ≥16 GB o GPU ≥8 GB: modelo completo con autonomía asistida.",
        )
    if hardware.ram_gb >= 8:
        return ModelChoice(
            "qwen3:4b", "ligero", False,
            "8-15 GB de RAM: modelo ligero, funcional sin ser pesado.",
        )
    return ModelChoice(
        "qwen3:1.7b", "mínimo", True,
        "Menos de 8 GB de RAM: modo solo lectura; ARES diagnostica y propone, no muta.",
    )


# -------------------------------------------------------------------- config


def user_config_path(env: Mapping[str, str] | None = None) -> Path:
    env = env if env is not None else os.environ
    xdg = env.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "ares" / "config.env"


def parse_env_file(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def load_config_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Config de /etc/ares y del usuario; el entorno real siempre gana."""
    merged: dict[str, str] = {}
    for path in (SYSTEM_CONFIG, user_config_path(env)):
        try:
            merged.update(parse_env_file(path.read_text()))
        except OSError:
            continue
    return merged


def config_value(key: str, default: str, env: Mapping[str, str] | None = None) -> str:
    env = env if env is not None else os.environ
    if env.get(key):
        return env[key]
    return load_config_env(env).get(key, default)


def write_user_config(choice: ModelChoice, *, env: Mapping[str, str] | None = None) -> Path:
    path = user_config_path(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    fallback = "qwen3:4b" if choice.model != "qwen3:4b" else "qwen3:1.7b"
    mode = "observe" if choice.read_only else "assisted"
    path.write_text(
        "# Configuración de ARES escrita por `ares setup`.\n"
        f"ARES_AI_MODEL={choice.model}\n"
        f"ARES_AI_FALLBACK_MODEL={fallback}\n"
        f"ARES_AI_BASE_URL={OLLAMA_BASE_URL}\n"
        f"ARES_AGENT_MODE={mode}\n"
        f"ARES_BROKER_SOCKET={BROKER_SOCKET}\n"
    )
    return path


# -------------------------------------------------------------------- ollama


class OllamaProbe(Protocol):
    def version(self) -> str | None: ...
    def installed_models(self) -> tuple[str, ...] | None: ...
    def capabilities(self, model: str) -> tuple[str, ...] | None: ...
    def tool_call_test(self, model: str) -> bool: ...


class HttpOllamaProbe:
    """Sondas HTTP a Ollama local usando solo la stdlib."""

    def __init__(self, base_url: str = OLLAMA_BASE_URL, timeout: float = 5.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, path: str, payload: dict[str, Any] | None = None) -> Any | None:
        data = json.dumps(payload).encode() if payload is not None else None
        request = urllib.request.Request(  # noqa: S310 - loopback fijo
            self.base_url + path,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST" if data else "GET",
        )
        try:
            with urllib.request.urlopen(  # noqa: S310 - loopback fijo
                request, timeout=self.timeout
            ) as response:
                return json.loads(response.read().decode())
        except (OSError, ValueError, urllib.error.URLError):
            return None

    def version(self) -> str | None:
        payload = self._request("/api/version")
        if isinstance(payload, dict) and isinstance(payload.get("version"), str):
            return str(payload["version"])
        return None

    def installed_models(self) -> tuple[str, ...] | None:
        payload = self._request("/api/tags")
        if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
            return None
        return tuple(
            item["name"]
            for item in payload["models"]
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        )

    def capabilities(self, model: str) -> tuple[str, ...] | None:
        payload = self._request("/api/show", {"model": model})
        if not isinstance(payload, dict):
            return None
        caps = payload.get("capabilities")
        if not isinstance(caps, list):
            return None
        return tuple(str(c) for c in caps)

    def tool_call_test(self, model: str) -> bool:
        """Prueba mínima: el modelo debe emitir un tool_call válido."""
        payload = self._request(
            "/api/chat",
            {
                "model": model,
                "stream": False,
                "think": False,
                "messages": [
                    {
                        "role": "user",
                        "content": "Usa la herramienta obtener_hora para decirme la hora.",
                    }
                ],
                "tools": [
                    {
                        "type": "function",
                        "function": {
                            "name": "obtener_hora",
                            "description": "Devuelve la hora actual del sistema",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
                "options": {"temperature": 0.0, "num_ctx": 4096, "num_predict": 256},
            },
        )
        if not isinstance(payload, dict):
            return False
        message = payload.get("message")
        if not isinstance(message, dict):
            return False
        calls = message.get("tool_calls")
        return isinstance(calls, list) and any(
            isinstance(c, dict)
            and isinstance(c.get("function"), dict)
            and c["function"].get("name") == "obtener_hora"
            for c in calls
        )


# -------------------------------------------------------------------- doctor


@dataclass
class DoctorReport:
    distro: Distro
    hardware: Hardware
    choice: ModelChoice
    checks: list[Check] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(c.status != "fail" for c in self.checks)


def run_doctor(
    *,
    distro: Distro | None = None,
    hardware: Hardware | None = None,
    probe: OllamaProbe | None = None,
    ollama_binary: str | None = None,
    broker_socket: Path = BROKER_SOCKET,
    env: Mapping[str, str] | None = None,
) -> DoctorReport:
    distro = distro or detect_distro()
    hardware = hardware or detect_hardware()
    choice = select_model(hardware)
    probe = probe or HttpOllamaProbe(config_value("ARES_AI_BASE_URL", OLLAMA_BASE_URL, env))
    checks: list[Check] = []

    checks.append(Check(
        "Distro", "ok" if distro.supported else "warn",
        f"{distro.name} — {distro.note}",
    ))
    checks.append(Check(
        "Memoria", "ok" if hardware.ram_gb >= 8 else "warn",
        f"{hardware.ram_gb:.1f} GB RAM · {hardware.cpu_count} CPU ({hardware.cpu_model})"
        + (f" · GPU {hardware.gpu_name} {hardware.vram_gb:.0f} GB" if hardware.vram_gb else ""),
    ))
    needed = choice.download_gb + 2
    checks.append(Check(
        "Disco", "ok" if hardware.disk_free_gb >= needed else "fail",
        f"{hardware.disk_free_gb:.1f} GB libres; el modelo {choice.model} "
        f"necesita ~{choice.download_gb:.1f} GB de descarga.",
    ))
    checks.append(Check(
        "Modelo recomendado", "warn" if choice.read_only else "ok",
        f"{choice.model} (nivel {choice.tier}). {choice.reason}",
    ))

    binary = ollama_binary if ollama_binary is not None else shutil.which("ollama")
    checks.append(Check(
        "Ollama (binario)", "ok" if binary else "fail",
        binary or "No encontrado; `ares setup` puede instalarlo con tu confirmación.",
    ))
    version = probe.version()
    checks.append(Check(
        "Ollama (servicio)", "ok" if version else "fail",
        f"Respondiendo en {OLLAMA_BASE_URL} (versión {version})." if version
        else f"Sin respuesta en {OLLAMA_BASE_URL}; ¿está corriendo `ollama serve`?",
    ))
    installed = probe.installed_models() if version else None
    if installed is None:
        checks.append(Check("Modelo instalado", "fail", "No se pudo consultar Ollama."))
    elif choice.model in installed:
        checks.append(Check("Modelo instalado", "ok", f"{choice.model} está descargado."))
    else:
        checks.append(Check(
            "Modelo instalado", "fail",
            f"Falta {choice.model}; descárgalo con `ares setup` u `ollama pull {choice.model}`.",
        ))
    if installed and choice.model in installed:
        caps = probe.capabilities(choice.model)
        if caps is None:
            checks.append(Check(
                "Capacidad tools", "warn",
                "Ollama no reportó capabilities; se verificará con la prueba de tool calling.",
            ))
        else:
            checks.append(Check(
                "Capacidad tools", "ok" if "tools" in caps else "fail",
                f"Capabilities: {', '.join(caps) or 'ninguna'}.",
            ))

    checks.append(Check(
        "Broker privilegiado", "ok" if broker_socket.exists() else "warn",
        f"Socket {broker_socket} activo." if broker_socket.exists() else
        "Sin socket del broker: las acciones que necesitan root devolverán "
        "broker_unavailable. Actívalo con `ares setup` o "
        "`sudo systemctl enable --now ares-broker`.",
    ))
    config_path = user_config_path(env)
    checks.append(Check(
        "Configuración", "ok" if config_path.exists() else "warn",
        str(config_path) if config_path.exists()
        else "Aún no existe; `ares setup` la escribe.",
    ))
    for module in ("pydantic", "httpx"):
        try:
            __import__(module)
            checks.append(Check(f"Dependencia {module}", "ok", "Importable."))
        except ImportError:
            checks.append(Check(
                f"Dependencia {module}", "fail",
                f"Falta python3-{module}; reinstala el paquete .deb de ARES.",
            ))
    return DoctorReport(distro=distro, hardware=hardware, choice=choice, checks=checks)


def format_doctor(report: DoctorReport) -> str:
    marks = {"ok": "✓", "warn": "⚠", "fail": "✗"}
    lines = ["ARES doctor — diagnóstico sin cambios", ""]
    for check in report.checks:
        lines.append(f"{marks[check.status]} {check.name}: {check.detail}")
    lines.append("")
    lines.append(
        "Todo listo: prueba `ares-agent chat \"¿Cómo está mi equipo?\"`."
        if report.ok
        else "Hay puntos por resolver; `ares setup` te guía paso a paso."
    )
    return "\n".join(lines)


# --------------------------------------------------------------------- setup


@dataclass
class SetupOptions:
    dry_run: bool = False
    yes: bool = False
    check_only: bool = False
    model_override: str | None = None
    skip_broker: bool = False


def _default_runner(argv: list[str]) -> int:
    print(f"  $ {' '.join(argv)}")
    try:
        return subprocess.run(argv, check=False).returncode  # noqa: S603 - argv fijo
    except OSError as exc:
        print(f"  ✗ No se pudo ejecutar: {exc}")
        return 1


def _default_confirm(question: str) -> bool:
    try:
        reply = input(f"{question} [s/N] ")
    except EOFError:
        return False
    return reply.strip().lower() in {"s", "si", "sí", "y", "yes"}


def plan_steps(
    distro: Distro, hardware: Hardware, choice: ModelChoice, *, ollama_present: bool,
    model_present: bool, broker_active: bool,
) -> list[str]:
    steps = [
        f"Distro detectada: {distro.name} ({distro.note})",
        f"Hardware: {hardware.ram_gb:.1f} GB RAM, {hardware.cpu_count} CPU, "
        f"{hardware.disk_free_gb:.1f} GB libres"
        + (f", GPU {hardware.gpu_name} {hardware.vram_gb:.0f} GB" if hardware.vram_gb else ""),
        f"Modelo elegido: {choice.model} (nivel {choice.tier}, "
        f"descarga ~{choice.download_gb:.1f} GB). {choice.reason}",
    ]
    if not ollama_present:
        steps.append(
            f"Instalar Ollama desde {OLLAMA_INSTALL_URL} "
            "(red + sistema, con confirmación)."
        )
    else:
        steps.append("Ollama ya está instalado.")
    if not model_present:
        steps.append(f"Descargar el modelo: ollama pull {choice.model} (red, con confirmación).")
    else:
        steps.append(f"El modelo {choice.model} ya está descargado.")
    steps.append("Verificar capacidad de herramientas con una prueba de tool calling.")
    steps.append(f"Escribir configuración en {user_config_path()}.")
    if not broker_active:
        steps.append(
            "Habilitar el broker privilegiado ares-broker (sudo systemctl, con confirmación)."
        )
    else:
        steps.append("El broker privilegiado ya está activo.")
    return steps


def run_setup(
    options: SetupOptions,
    *,
    distro: Distro | None = None,
    hardware: Hardware | None = None,
    probe: OllamaProbe | None = None,
    runner: Runner | None = None,
    confirm: Confirm | None = None,
    out: Out = print,
    env: Mapping[str, str] | None = None,
    broker_socket: Path = BROKER_SOCKET,
) -> int:
    distro = distro or detect_distro()
    hardware = hardware or detect_hardware()
    choice = select_model(hardware)
    if options.model_override:
        choice = ModelChoice(
            options.model_override, "manual", choice.read_only,
            "Modelo forzado por el usuario (--model).",
        )
    probe = probe or HttpOllamaProbe(config_value("ARES_AI_BASE_URL", OLLAMA_BASE_URL, env))
    runner = runner or _default_runner
    confirm = confirm or _default_confirm

    def ask(question: str) -> bool:
        return True if options.yes else confirm(question)

    out("ARES setup — dejemos tu equipo listo para chatear con el agente.")
    out("")
    if not distro.supported:
        out(f"⚠ {distro.name}: {distro.note}")
    if choice.read_only:
        out(f"⚠ {choice.reason}")

    ollama_binary = shutil.which("ollama")
    installed = probe.installed_models()
    model_present = bool(installed and choice.model in installed)
    broker_active = broker_socket.exists()

    for step in plan_steps(
        distro, hardware, choice,
        ollama_present=bool(ollama_binary), model_present=model_present,
        broker_active=broker_active,
    ):
        out(f"  · {step}")
    out("")

    if options.dry_run:
        out("Modo --dry-run: no se cambió nada. Quita --dry-run para aplicar.")
        return 0
    if hardware.disk_free_gb < choice.download_gb + 1 and not model_present:
        out(
            f"✗ Espacio insuficiente: {hardware.disk_free_gb:.1f} GB libres y el modelo "
            f"necesita ~{choice.download_gb:.1f} GB. Libera espacio y reintenta."
        )
        return 1

    # 1. Ollama presente y respondiendo.
    if not ollama_binary:
        if not ask(f"¿Instalar Ollama desde {OLLAMA_INSTALL_URL}? Toca el sistema y usa red."):
            out("Sin Ollama no hay agente. Instálalo y vuelve a correr `ares setup`.")
            return 1
        code = runner(["sh", "-c", f"curl -fsSL {OLLAMA_INSTALL_URL} | sh"])
        if code != 0:
            out("✗ La instalación de Ollama falló; revisa la salida anterior.")
            return 1
        ollama_binary = shutil.which("ollama") or "ollama"
    if probe.version() is None:
        if ask("Ollama no responde. ¿Intentar arrancarlo con systemctl (sudo)?"):
            runner(["sudo", "systemctl", "enable", "--now", "ollama"])
        if probe.version() is None:
            out(
                "✗ Ollama sigue sin responder en "
                f"{OLLAMA_BASE_URL}. Arráncalo (`ollama serve` o el servicio) y reintenta."
            )
            return 1

    # 2. Modelo descargado.
    installed = probe.installed_models() or ()
    if choice.model not in installed:
        if not ask(
            f"¿Descargar {choice.model} (~{choice.download_gb:.1f} GB)? "
            "Es la única descarga grande; después ARES funciona local."
        ):
            out(f"Descarga omitida. Cuando quieras: `ollama pull {choice.model}`.")
            return 1
        if runner([ollama_binary, "pull", choice.model]) != 0:
            out("✗ La descarga del modelo falló.")
            return 1

    # 3. Capacidad de herramientas: capabilities + prueba real de tool call.
    caps = probe.capabilities(choice.model)
    if caps is not None and "tools" not in caps:
        out(
            f"✗ {choice.model} no reporta capacidad `tools` "
            f"({', '.join(caps) or 'ninguna'}); ARES necesita un modelo con tool calling."
        )
        return 1
    out("Verificando que el modelo llama herramientas…")
    if probe.tool_call_test(choice.model):
        out("✓ El modelo emitió un tool_call válido.")
    else:
        out(
            "⚠ La prueba de tool calling no produjo la llamada esperada. "
            "El modelo puede decidir mal; considera bajar de nivel o reintentar. "
            "La configuración se escribe igual, en modo asistido."
        )

    # 4. Configuración del usuario.
    config_path = write_user_config(choice, env=env)
    out(f"✓ Configuración escrita en {config_path} (modelo {choice.model}).")

    # 5. Broker privilegiado (opcional pero recomendado).
    if not options.skip_broker and not broker_socket.exists():
        uid = os.getuid() if hasattr(os, "getuid") else 1000
        if ask(
            "¿Habilitar el broker privilegiado ares-broker? "
            "Permite acciones con root solo desde la allowlist, con confirmación."
        ):
            runner([
                "sudo", "sh", "-c",
                f"printf 'ARES_BROKER_ALLOW_UID={uid}\\n' > {BROKER_ENV}",
            ])
            if runner(["sudo", "systemctl", "enable", "--now", "ares-broker"]) != 0:
                out(
                    "⚠ No se pudo habilitar ares-broker (¿systemd?). "
                    "ARES funcionará en lectura y acciones de usuario."
                )
            else:
                out("✓ Broker habilitado.")
        else:
            out("Broker omitido: las acciones con root devolverán broker_unavailable.")

    out("")
    out("Listo. Tu primer chat:")
    out('  ares-agent chat "¿Cómo está mi equipo?"')
    out('  ares-agent chat "No tengo internet"')
    if choice.read_only:
        out("Nota: equipo ligero → modo solo lectura por defecto (observe).")
    return 0


def firstboot_config(
    *,
    hardware: Hardware | None = None,
    probe: OllamaProbe | None = None,
    env: Mapping[str, str] | None = None,
    out: Out = print,
) -> int:
    """Primer arranque de la USB: config según hardware, sin red.

    Elige entre los modelos YA instalados (la imagen trae qwen3:4b);
    si el hardware da para qwen3:8b pero no está, lo deja anotado como
    descarga opcional y usa el 4b para funcionar offline desde ya.
    """
    hardware = hardware or detect_hardware()
    ideal = select_model(hardware)
    probe = probe or HttpOllamaProbe(config_value("ARES_AI_BASE_URL", OLLAMA_BASE_URL, env))
    installed = probe.installed_models() or ()
    if ideal.model in installed:
        choice = ideal
    elif "qwen3:4b" in installed:
        choice = ModelChoice(
            "qwen3:4b", "precargado", ideal.read_only,
            f"Modelo precargado en la USB. Tu hardware da para {ideal.model}: "
            f"descárgalo cuando tengas red con `ollama pull {ideal.model}`.",
        )
    elif installed:
        choice = ModelChoice(installed[0], "precargado", ideal.read_only,
                              "Modelo precargado en la USB.")
    else:
        choice = ideal
        out(f"⚠ Ollama aún no reporta modelos; se configura {ideal.model} por hardware.")
    path = write_user_config(choice, env=env)
    out(f"ARES listo: modelo {choice.model} (config en {path}). {choice.reason}")
    return 0


def main_setup(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="ares setup", description="Configura ARES según tu hardware (en español, guiado)"
    )
    parser.add_argument("--dry-run", action="store_true", help="Muestra el plan sin cambiar nada")
    parser.add_argument("--yes", action="store_true", help="Acepta las confirmaciones")
    parser.add_argument("--check", action="store_true", help="Solo diagnóstico (como ares doctor)")
    parser.add_argument("--model", help="Forzar un modelo (p. ej. qwen3:4b)")
    parser.add_argument("--skip-broker", action="store_true", help="No habilitar el broker")
    parser.add_argument(
        "--firstboot", action="store_true",
        help="Primer arranque USB: escribe config según hardware, sin red",
    )
    args = parser.parse_args(argv)
    if args.firstboot:
        return firstboot_config()
    if args.check:
        report = run_doctor()
        print(format_doctor(report))
        return 0 if report.ok else 1
    return run_setup(SetupOptions(
        dry_run=args.dry_run, yes=args.yes, model_override=args.model,
        skip_broker=args.skip_broker,
    ))


def main_doctor(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="ares doctor", description="Diagnóstico de ARES sin cambiar nada"
    )
    parser.parse_args(argv)
    report = run_doctor()
    print(format_doctor(report))
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main_setup())
