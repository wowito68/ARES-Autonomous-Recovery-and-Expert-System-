# ruff: noqa: ASYNC240  # intentional: bounded local filesystem ops / timeout API
"""Typed tool catalog: the model's hands.

Each tool has a Pydantic argument schema (``extra="forbid"``), a risk tier,
an implementation built on the allowlisted executor, and -- for mutations --
a verifier. The model sees concepts (``package_install``), never distro
commands. No generic shell tool exists.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import socket
import tarfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from ares.agentloop.executor import CommandResult, Executor
from ares.agentloop.models import Risk, ToolResult

_UNIT = re.compile(r"^[A-Za-z0-9_.@-]+\.(service|socket|timer|target|mount)$")
_PACKAGE = re.compile(r"^[a-z0-9][a-z0-9+.-]{0,127}$")


@dataclass(slots=True)
class ToolContext:
    executor: Executor
    home: Path = field(default_factory=Path.home)
    state_dir: Path = field(default_factory=lambda: Path.home() / ".local" / "state" / "ares")


Handler = Callable[[ToolContext, dict[str, Any]], Awaitable[ToolResult]]
Preview = Callable[[ToolContext, dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    description: str
    risk: Risk
    args_model: type[BaseModel]
    handler: Handler
    privileged: bool = False
    reversible: str = ""
    preview: Preview | None = None

    @property
    def model_name(self) -> str:
        """Name exposed to the model (dots are unsafe in some templates)."""
        return self.name.replace(".", "_")

    def schema(self) -> dict[str, Any]:
        params = self.args_model.model_json_schema()
        params.pop("title", None)
        return {
            "type": "function",
            "function": {
                "name": self.model_name,
                "description": self.description,
                "parameters": params,
            },
        }


class NoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _result(tool: str, risk: Risk, ok: bool, summary: str, **kw: Any) -> ToolResult:
    return ToolResult(tool=tool, ok=ok, summary=summary, risk=risk, **kw)


def _cmd_failure(tool: str, risk: Risk, res: CommandResult, what: str) -> ToolResult:
    if res.unavailable:
        return _result(
            tool,
            risk,
            False,
            f"{what}: no disponible en este sistema.",
            error=res.stderr.strip()[:500],
            hint="Informa al usuario y propón una alternativa; no reintentes igual.",
        )
    if res.timed_out:
        return _result(tool, risk, False, f"{what}: tiempo de espera agotado.", error="timeout")
    return _result(
        tool,
        risk,
        False,
        f"{what} falló (código {res.returncode}).",
        error=res.output_tail(15)[:1500],
    )


# ---------------------------------------------------------------- system/logs


async def _system_info(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    data: dict[str, Any] = {}
    os_release = Path("/etc/os-release")
    if os_release.is_file():
        for line in os_release.read_text(errors="replace").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                if key in {"NAME", "VERSION_ID", "ID", "PRETTY_NAME"}:
                    data[key.lower()] = value.strip('"')
    data["kernel"] = os.uname().release
    data["hostname"] = socket.gethostname()
    mem = _meminfo()
    if mem:
        data["ram_total_gb"] = round(mem.get("MemTotal", 0) / 1_048_576, 1)
        data["ram_available_gb"] = round(mem.get("MemAvailable", 0) / 1_048_576, 1)
    data["cpu_count"] = os.cpu_count()
    uptime = Path("/proc/uptime")
    if uptime.is_file():
        data["uptime_hours"] = round(float(uptime.read_text().split()[0]) / 3600, 1)
    return _result(
        "system.info",
        Risk.R0_READ,
        True,
        f"{data.get('pretty_name', 'Linux')} · kernel {data['kernel']} · "
        f"RAM {data.get('ram_available_gb', '?')}/{data.get('ram_total_gb', '?')} GB libres",
        data=data,
    )


def _meminfo() -> dict[str, int]:
    out: dict[str, int] = {}
    path = Path("/proc/meminfo")
    if path.is_file():
        for line in path.read_text(errors="replace").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                out[parts[0].rstrip(":")] = int(parts[1])
    return out


async def _system_resources(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    mem = _meminfo()
    load = os.getloadavg() if hasattr(os, "getloadavg") else (0.0, 0.0, 0.0)
    data: dict[str, Any] = {
        "load_1_5_15": [round(x, 2) for x in load],
        "ram_used_percent": _percent(
            mem.get("MemTotal", 0) - mem.get("MemAvailable", 0), mem.get("MemTotal", 0)
        ),
        "swap_used_percent": _percent(
            mem.get("SwapTotal", 0) - mem.get("SwapFree", 0), mem.get("SwapTotal", 0)
        ),
    }
    res = await ctx.executor.run("ps", ["-eo", "pid,pcpu,pmem,comm", "--sort=-pcpu"])
    if res.ok:
        data["top_processes"] = res.stdout.strip().splitlines()[1:8]
    disk = shutil.disk_usage("/")
    data["disk_root_used_percent"] = _percent(disk.used, disk.total)
    data["disk_root_free_gb"] = round(disk.free / 1e9, 1)
    return _result(
        "system.resources",
        Risk.R0_READ,
        True,
        f"RAM {data['ram_used_percent']}% · disco / {data['disk_root_used_percent']}% "
        f"({data['disk_root_free_gb']} GB libres) · carga {data['load_1_5_15'][0]}",
        data=data,
    )


def _percent(part: float, total: float) -> float:
    return round(100.0 * part / total, 1) if total else 0.0


class LogsQueryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    unit: Annotated[str | None, Field(max_length=128)] = None
    priority: Annotated[str, Field(pattern=r"^(emerg|alert|crit|err|warning|notice|info)$")] = "err"
    lines: Annotated[int, Field(ge=1, le=100)] = 30
    since: Annotated[str | None, Field(max_length=64)] = None


async def _logs_query(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    argv = ["--no-pager", "-o", "short-iso", "-p", args["priority"], "-n", str(args["lines"])]
    if args.get("unit"):
        if not _UNIT.fullmatch(args["unit"]):
            return _result(
                "logs.query",
                Risk.R0_READ,
                False,
                "Unidad inválida.",
                error="unit must look like name.service",
            )
        argv += ["-u", args["unit"]]
    if args.get("since"):
        argv += ["--since", args["since"]]
    res = await ctx.executor.run("journalctl", argv)
    if not res.ok and res.unavailable:
        return _cmd_failure("logs.query", Risk.R0_READ, res, "journalctl")
    lines = [ln for ln in res.stdout.splitlines() if ln.strip()][-args["lines"] :]
    return _result(
        "logs.query",
        Risk.R0_READ,
        True,
        f"{len(lines)} líneas de log (prioridad {args['priority']}).",
        data={"lines": lines},
    )


async def _logs_boot_errors(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    res = await ctx.executor.run(
        "journalctl", ["--no-pager", "-b", "-p", "err", "-n", "40", "-o", "short-iso"]
    )
    if res.unavailable:
        return _cmd_failure("logs.boot_errors", Risk.R0_READ, res, "journalctl")
    lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
    return _result(
        "logs.boot_errors",
        Risk.R0_READ,
        True,
        f"{len(lines)} errores en el arranque actual.",
        data={"lines": lines[-40:]},
    )


# ------------------------------------------------------------------- services


class UnitArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    unit: Annotated[str, Field(max_length=128)]


def _valid_unit(unit: str) -> bool:
    return bool(_UNIT.fullmatch(unit)) and ".." not in unit


async def _service_status(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    unit = args["unit"]
    if not _valid_unit(unit):
        return _result(
            "service.status",
            Risk.R0_READ,
            False,
            "Unidad inválida.",
            error="unit must look like name.service",
        )
    res = await ctx.executor.run(
        "systemctl",
        [
            "show",
            unit,
            "--no-pager",
            "-p",
            "Id,LoadState,ActiveState,SubState,UnitFileState,ExecMainStatus",
        ],
    )
    if res.unavailable:
        return _cmd_failure("service.status", Risk.R0_READ, res, "systemctl")
    props = dict(line.split("=", 1) for line in res.stdout.splitlines() if "=" in line)
    active = props.get("ActiveState", "unknown")
    return _result(
        "service.status",
        Risk.R0_READ,
        True,
        f"{unit}: {active} ({props.get('SubState', '?')}), "
        f"arranque: {props.get('UnitFileState', '?')}",
        data={"unit": unit, **props},
    )


async def _service_list_failed(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    res = await ctx.executor.run("systemctl", ["--failed", "--no-legend", "--no-pager", "--plain"])
    if res.unavailable:
        return _cmd_failure("service.list_failed", Risk.R0_READ, res, "systemctl")
    units = [ln.split()[0] for ln in res.stdout.splitlines() if ln.strip()]
    return _result(
        "service.list_failed",
        Risk.R0_READ,
        True,
        f"{len(units)} unidades fallidas." if units else "Sin unidades fallidas.",
        data={"failed_units": units},
    )


async def _service_logs(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    result = await _logs_query(
        ctx, {"unit": args["unit"], "priority": "info", "lines": 40, "since": None}
    )
    result.tool = "service.logs"
    return result


def _service_action(action: str, verify_active: bool | None) -> Handler:
    async def handler(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        unit = args["unit"]
        name = f"service.{action}"
        if not _valid_unit(unit):
            return _result(
                name,
                Risk.R1_REVERSIBLE,
                False,
                "Unidad inválida.",
                error="unit must look like name.service",
            )
        before = await ctx.executor.run("systemctl", ["is-active", unit])
        res = await ctx.executor.run_privileged(
            "systemctl", [action, unit], tool=name, arguments=args, timeout=60
        )
        if not res.ok:
            return _cmd_failure(name, Risk.R1_REVERSIBLE, res, f"systemctl {action} {unit}")
        verified: bool | None = None
        evidence: dict[str, Any] = {"before": before.stdout.strip()}
        if verify_active is not None:
            check = await ctx.executor.run("systemctl", ["is-active", unit])
            evidence["after"] = check.stdout.strip()
            verified = (check.stdout.strip() == "active") is verify_active
        elif action in {"enable", "disable"}:
            check = await ctx.executor.run("systemctl", ["is-enabled", unit])
            evidence["after"] = check.stdout.strip()
            verified = check.stdout.strip() == ("enabled" if action == "enable" else "disabled")
        return _result(
            name,
            Risk.R1_REVERSIBLE,
            verified is not False,
            f"{action} {unit}: hecho" + (", verificado." if verified else "."),
            data=evidence,
            verified=verified,
        )

    return handler


# ------------------------------------------------------------------- packages


class PackageArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    package: Annotated[str, Field(max_length=128)]


class PackageSearchArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: Annotated[str, Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9+._ -]+$")]


def _valid_package(name: str) -> bool:
    return bool(_PACKAGE.fullmatch(name))


async def _package_search(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    res = await ctx.executor.run("apt-cache", ["search", "--names-only", args["query"]])
    if res.unavailable:
        return _cmd_failure("package.search", Risk.R0_READ, res, "apt-cache")
    hits = [ln.split(" - ")[0] for ln in res.stdout.splitlines() if ln.strip()][:20]
    return _result(
        "package.search",
        Risk.R0_READ,
        True,
        f"{len(hits)} paquetes coinciden con «{args['query']}».",
        data={"packages": hits},
    )


async def _package_info(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    pkg = args["package"]
    if not _valid_package(pkg):
        return _result(
            "package.info",
            Risk.R0_READ,
            False,
            "Nombre de paquete inválido.",
            error="invalid package name",
        )
    installed = await ctx.executor.run("dpkg-query", ["-W", "-f=${Status} ${Version}", pkg])
    policy = await ctx.executor.run("apt-cache", ["policy", pkg])
    is_installed = installed.ok and "install ok installed" in installed.stdout
    candidate = ""
    for line in policy.stdout.splitlines():
        if "Candidate:" in line:
            candidate = line.split(":", 1)[1].strip()
    return _result(
        "package.info",
        Risk.R0_READ,
        True,
        f"{pkg}: {'instalado' if is_installed else 'no instalado'}"
        + (f", candidato {candidate}" if candidate else ""),
        data={
            "package": pkg,
            "installed": is_installed,
            "version": installed.stdout.strip(),
            "candidate": candidate,
        },
    )


async def _package_preview(ctx: ToolContext, args: dict[str, Any], action: str) -> dict[str, Any]:
    res = await ctx.executor.run("apt-get", ["-s", action, "-y", args["package"]], timeout=60)
    changes = [ln for ln in res.stdout.splitlines() if ln.startswith(("Inst ", "Remv ", "Conf "))]
    return {
        "simulation_ok": res.ok,
        "changes": changes[:30],
        "simulation_tail": res.output_tail(10),
    }


async def _package_install_preview(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    return await _package_preview(ctx, args, "install")


async def _package_remove_preview(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    return await _package_preview(ctx, args, "remove")


def _package_action(action: str, risk: Risk) -> Handler:
    async def handler(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        pkg = args["package"]
        name = f"package.{action}"
        if not _valid_package(pkg):
            return _result(
                name, risk, False, "Nombre de paquete inválido.", error="invalid package name"
            )
        preview = await _package_preview(ctx, args, action)
        if not preview["simulation_ok"]:
            return _result(
                name,
                risk,
                False,
                f"La simulación de {action} {pkg} falló; no se tocó nada.",
                error=str(preview["simulation_tail"])[:1200],
                data=preview,
            )
        res = await ctx.executor.run_privileged(
            "apt-get", [action, "-y", pkg], tool=name, arguments=args, timeout=600
        )
        if not res.ok:
            return _cmd_failure(name, risk, res, f"apt-get {action} {pkg}")
        check = await ctx.executor.run("dpkg-query", ["-W", "-f=${Status}", pkg])
        installed = check.ok and "install ok installed" in check.stdout
        verified = installed if action == "install" else not installed
        return _result(
            name,
            risk,
            verified,
            f"{pkg} {'instalado' if action == 'install' else 'desinstalado'}"
            + (", verificado con dpkg." if verified else " (verificación falló)."),
            data={"changes": preview["changes"]},
            verified=verified,
        )

    return handler


async def _package_update_index(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    res = await ctx.executor.run_privileged(
        "apt-get", ["update"], tool="package.update_index", arguments={}, timeout=300
    )
    if not res.ok:
        return _cmd_failure("package.update_index", Risk.R1_REVERSIBLE, res, "apt-get update")
    return _result(
        "package.update_index",
        Risk.R1_REVERSIBLE,
        True,
        "Índice de paquetes actualizado.",
        verified=True,
    )


async def _package_upgradable(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    res = await ctx.executor.run("apt-get", ["-s", "upgrade"], timeout=120)
    if res.unavailable:
        return _cmd_failure("package.upgradable", Risk.R0_READ, res, "apt-get")
    pkgs = [ln.split()[1] for ln in res.stdout.splitlines() if ln.startswith("Inst ")]
    return _result(
        "package.upgradable",
        Risk.R0_READ,
        True,
        f"{len(pkgs)} paquetes actualizables.",
        data={"packages": pkgs[:50]},
    )


# ---------------------------------------------------------------------- network


async def _network_status(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    data: dict[str, Any] = {}
    ip_res = await ctx.executor.run("ip", ["-j", "addr", "show"])
    if ip_res.ok:
        try:
            ifaces = json.loads(ip_res.stdout)
            data["interfaces"] = [
                {
                    "name": i.get("ifname"),
                    "state": i.get("operstate"),
                    "addresses": [
                        a.get("local") for a in i.get("addr_info", []) if a.get("family") == "inet"
                    ],
                }
                for i in ifaces
                if i.get("ifname") != "lo"
            ]
        except ValueError:
            pass
    route = await ctx.executor.run("ip", ["route", "show", "default"])
    data["default_route"] = route.stdout.strip() or None
    gateway = None
    if route.ok and "via" in route.stdout:
        parts = route.stdout.split()
        gateway = parts[parts.index("via") + 1] if "via" in parts else None
    data["gateway"] = gateway
    if gateway:
        ping = await ctx.executor.run("ping", ["-c", "1", "-W", "2", gateway], timeout=5)
        data["gateway_reachable"] = ping.ok
    data["dns_ok"] = await _dns_ok("debian.org")
    data["internet_ok"] = bool(data.get("gateway_reachable")) and data["dns_ok"]
    nm = await ctx.executor.run("nmcli", ["-t", "-f", "STATE", "general", "status"])
    if nm.ok:
        data["networkmanager_state"] = nm.stdout.strip()
    if data["internet_ok"]:
        summary = "Red OK: gateway responde y DNS resuelve."
    elif not data.get("default_route"):
        summary = "Sin ruta por defecto: probablemente no hay conexión local."
    elif gateway and not data.get("gateway_reachable"):
        summary = "Hay ruta pero el gateway no responde: problema de red local/wifi."
    elif not data["dns_ok"]:
        summary = "Red local OK pero DNS no resuelve."
    else:
        summary = "Estado de red parcial; revisa los datos."
    return _result("network.status", Risk.R0_READ, True, summary, data=data)


async def _dns_ok(host: str) -> bool:
    try:
        await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(host, 443), timeout=4)
        return True
    except (OSError, TimeoutError):
        return False


async def _network_dns_test(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    ok = await _dns_ok("debian.org")
    return _result(
        "network.dns_test",
        Risk.R0_READ,
        True,
        "DNS resuelve correctamente." if ok else "DNS NO resuelve.",
        data={"dns_ok": ok},
    )


async def _network_restart(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    res = await ctx.executor.run_privileged(
        "systemctl",
        ["restart", "NetworkManager.service"],
        tool="network.restart",
        arguments={},
        timeout=90,
    )
    if not res.ok:
        return _cmd_failure("network.restart", Risk.R1_REVERSIBLE, res, "reiniciar NetworkManager")
    await asyncio.sleep(2)
    status = await _network_status(ctx, {})
    return _result(
        "network.restart",
        Risk.R1_REVERSIBLE,
        True,
        "NetworkManager reiniciado. " + status.summary,
        data=status.data,
        verified=bool(status.data.get("internet_ok")),
    )


async def _wifi_scan(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    res = await ctx.executor.run(
        "nmcli", ["-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list"], timeout=30
    )
    if res.unavailable:
        return _cmd_failure("network.wifi_scan", Risk.R0_READ, res, "nmcli")
    networks = [ln for ln in res.stdout.splitlines() if ln.strip()][:20]
    return _result(
        "network.wifi_scan",
        Risk.R0_READ,
        True,
        f"{len(networks)} redes wifi visibles.",
        data={"networks": networks},
    )


class WifiConnectArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ssid: Annotated[str, Field(min_length=1, max_length=64)]


async def _wifi_connect(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    # No password handling in the MVP: only already-known networks reconnect.
    res = await ctx.executor.run_privileged(
        "nmcli",
        ["connection", "up", "id", args["ssid"]],
        tool="network.wifi_connect",
        arguments=args,
        timeout=90,
    )
    if not res.ok:
        return _result(
            "network.wifi_connect",
            Risk.R2_IMPACTING,
            False,
            f"No se pudo conectar a «{args['ssid']}» (solo redes ya conocidas; "
            "ARES no maneja contraseñas wifi en el MVP).",
            error=res.output_tail(8)[:800],
        )
    status = await _network_status(ctx, {})
    return _result(
        "network.wifi_connect",
        Risk.R2_IMPACTING,
        True,
        f"Conectado a «{args['ssid']}». " + status.summary,
        data=status.data,
        verified=bool(status.data.get("internet_ok")),
    )


# ------------------------------------------------------------------------ audio


async def _audio_status(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    res = await ctx.executor.run("wpctl", ["status"])
    if res.ok:
        sinks = [
            ln.strip()
            for ln in res.stdout.splitlines()
            if "Sinks:" in ln or ("*" in ln and "vol:" in ln)
        ]
        return _result(
            "audio.status",
            Risk.R0_READ,
            True,
            "Audio (PipeWire): " + ("; ".join(sinks[:3]) or "sin salidas"),
            data={"wpctl": res.stdout[:3000]},
        )
    pactl = await ctx.executor.run("pactl", ["info"])
    if pactl.ok:
        info = {
            ln.split(":", 1)[0].strip(): ln.split(":", 1)[1].strip()
            for ln in pactl.stdout.splitlines()
            if ":" in ln
        }
        return _result(
            "audio.status",
            Risk.R0_READ,
            True,
            f"Salida por defecto: {info.get('Default Sink', '?')}",
            data=info,
        )
    return _result(
        "audio.status",
        Risk.R0_READ,
        False,
        "No se encontró PipeWire/PulseAudio (wpctl/pactl no disponibles).",
        error="audio stack unavailable",
        hint="Puede que el servicio de audio de usuario no esté corriendo.",
    )


class AudioDefaultArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_id: Annotated[int, Field(ge=0, le=100000)]


async def _audio_set_default(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    res = await ctx.executor.run("wpctl", ["set-default", str(args["device_id"])])
    if not res.ok:
        return _cmd_failure("audio.set_default", Risk.R1_REVERSIBLE, res, "wpctl set-default")
    status = await _audio_status(ctx, {})
    return _result(
        "audio.set_default",
        Risk.R1_REVERSIBLE,
        True,
        f"Salida de audio cambiada al dispositivo {args['device_id']}.",
        data=status.data,
        verified=status.ok,
    )


class AudioVolumeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    percent: Annotated[int, Field(ge=0, le=100)]


async def _audio_set_volume(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    res = await ctx.executor.run(
        "wpctl", ["set-volume", "@DEFAULT_AUDIO_SINK@", f"{args['percent']}%"]
    )
    if not res.ok:
        return _cmd_failure("audio.set_volume", Risk.R1_REVERSIBLE, res, "wpctl set-volume")
    return _result(
        "audio.set_volume",
        Risk.R1_REVERSIBLE,
        True,
        f"Volumen al {args['percent']}%.",
        verified=True,
    )


async def _audio_unmute(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    res = await ctx.executor.run("wpctl", ["set-mute", "@DEFAULT_AUDIO_SINK@", "0"])
    if not res.ok:
        return _cmd_failure("audio.unmute", Risk.R1_REVERSIBLE, res, "wpctl set-mute")
    return _result("audio.unmute", Risk.R1_REVERSIBLE, True, "Audio des-silenciado.", verified=True)


async def _audio_restart(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    res = await ctx.executor.run(
        "systemctl", ["--user", "restart", "pipewire.service", "wireplumber.service"], timeout=60
    )
    if not res.ok:
        return _cmd_failure("audio.restart", Risk.R1_REVERSIBLE, res, "reiniciar PipeWire")
    await asyncio.sleep(1)
    status = await _audio_status(ctx, {})
    return _result(
        "audio.restart",
        Risk.R1_REVERSIBLE,
        True,
        "PipeWire/WirePlumber reiniciados. " + status.summary,
        data=status.data,
        verified=status.ok,
    )


# ------------------------------------------------------------------ files/config


def _dir_size(path: Path, *, max_files: int = 20000) -> int:
    total = 0
    count = 0
    for root, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [d for d in dirs if not Path(root, d).is_symlink()]
        for name in files:
            count += 1
            if count > max_files:
                return total
            try:
                total += Path(root, name).lstat().st_size
            except OSError:
                continue
    return total


async def _files_disk_usage(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    disk = shutil.disk_usage("/")
    home_disk = shutil.disk_usage(ctx.home)
    candidates: list[dict[str, Any]] = []
    for name in (".cache", ".local/share/Trash", ".local/share", "Downloads", ".mozilla"):
        path = ctx.home / name
        if path.exists():
            candidates.append({"path": str(path), "size_gb": round(_dir_size(path) / 1e9, 2)})
    candidates.sort(key=lambda c: -float(c["size_gb"]))
    return _result(
        "files.disk_usage",
        Risk.R0_READ,
        True,
        f"/ al {_percent(disk.used, disk.total)}% "
        f"({round(disk.free / 1e9, 1)} GB libres); home con "
        f"{round(home_disk.free / 1e9, 1)} GB libres.",
        data={
            "root_free_gb": round(disk.free / 1e9, 1),
            "root_used_percent": _percent(disk.used, disk.total),
            "biggest_home_dirs": candidates,
        },
    )


class LargeFilesArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min_mb: Annotated[int, Field(ge=10, le=100000)] = 500
    limit: Annotated[int, Field(ge=1, le=50)] = 20


async def _files_large_files(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    threshold = args["min_mb"] * 1_000_000
    found: list[dict[str, Any]] = []
    scanned = 0
    for root, dirs, files in os.walk(ctx.home, followlinks=False):
        dirs[:] = [d for d in dirs if d not in {".cache"} and not Path(root, d).is_symlink()]
        for name in files:
            scanned += 1
            if scanned > 60000:
                break
            path = Path(root, name)
            try:
                size = path.lstat().st_size
            except OSError:
                continue
            if size >= threshold:
                found.append({"path": str(path), "size_gb": round(size / 1e9, 2)})
    found.sort(key=lambda f: -f["size_gb"])
    return _result(
        "files.large_files",
        Risk.R0_READ,
        True,
        f"{len(found)} archivos ≥ {args['min_mb']} MB en el home.",
        data={"files": found[: args["limit"]]},
    )


def _cleanup_targets(home: Path) -> list[Path]:
    return [home / ".cache", home / ".local" / "share" / "Trash"]


async def _files_cleanup_candidates(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    items: list[dict[str, Any]] = []
    for path in _cleanup_targets(ctx.home):
        if path.exists():
            items.append({"path": str(path), "size_gb": round(_dir_size(path) / 1e9, 3)})
    total = round(sum(float(i["size_gb"]) for i in items), 3)
    return _result(
        "files.cleanup_candidates",
        Risk.R0_READ,
        True,
        f"Se pueden liberar ~{total} GB de cachés/papelera.",
        data={"candidates": items, "total_gb": total},
    )


class DeleteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paths: Annotated[list[str], Field(min_length=1, max_length=200)]


def _is_safe_delete(home: Path, path: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    for base in _cleanup_targets(home):
        base_resolved = base.resolve() if base.exists() else base
        if resolved == base_resolved or base_resolved in resolved.parents:
            return resolved != home.resolve()
    return False


async def _files_delete_preview(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    for raw in args["paths"]:
        path = Path(raw).expanduser()
        size = _dir_size(path) if path.is_dir() else (path.lstat().st_size if path.exists() else 0)
        entries.append(
            {
                "path": str(path),
                "size_gb": round(size / 1e9, 3),
                "safe": _is_safe_delete(ctx.home, path),
            }
        )
    return {"entries": entries, "total_gb": round(sum(float(e["size_gb"]) for e in entries), 3)}


async def _files_delete(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    preview = await _files_delete_preview(ctx, args)
    unsafe = [e["path"] for e in preview["entries"] if not e["safe"]]
    if unsafe:
        return _result(
            "files.delete",
            Risk.R3_DESTRUCTIVE,
            False,
            "Borrado rechazado: rutas fuera de la lista segura "
            "(solo ~/.cache y papelera en el MVP).",
            error=f"unsafe paths: {unsafe}",
            data=preview,
        )
    freed = 0
    for raw in args["paths"]:
        path = Path(raw).expanduser()
        if not path.exists():
            continue
        freed += _dir_size(path) if path.is_dir() else path.lstat().st_size
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
            path.mkdir(parents=True, exist_ok=True)
        else:
            path.unlink(missing_ok=True)
    return _result(
        "files.delete",
        Risk.R3_DESTRUCTIVE,
        True,
        f"Liberados ~{round(freed / 1e9, 3)} GB.",
        data={"freed_gb": round(freed / 1e9, 3), **preview},
        verified=True,
    )


def _config_allowed(home: Path, path: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    allowed_roots = [
        home / ".config",
        home / ".local" / "share" / "applications",
        Path("/etc/ares"),
        Path("/etc/NetworkManager/conf.d"),
    ]
    for root in allowed_roots:
        root_resolved = root.resolve() if root.exists() else root
        if resolved == root_resolved or root_resolved in resolved.parents:
            return True
    return False


class ConfigReadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: Annotated[str, Field(max_length=512)]


class ConfigWriteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: Annotated[str, Field(max_length=512)]
    content: Annotated[str, Field(max_length=100000)]


async def _config_read(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    path = Path(args["path"]).expanduser()
    if not _config_allowed(ctx.home, path):
        return _result(
            "config.read",
            Risk.R0_READ,
            False,
            "Ruta fuera de la allowlist de configuración.",
            error="path not allowed",
        )
    if not path.is_file():
        return _result("config.read", Risk.R0_READ, False, f"No existe {path}.", error="not found")
    text = path.read_text(errors="replace")[:6000]
    return _result(
        "config.read",
        Risk.R0_READ,
        True,
        f"Contenido de {path}.",
        data={"path": str(path), "content": text},
    )


async def _config_write_preview(ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    path = Path(args["path"]).expanduser()
    old = path.read_text(errors="replace") if path.is_file() else ""
    return {
        "path": str(path),
        "old_chars": len(old),
        "new_chars": len(args["content"]),
        "old_preview": old[:1000],
        "new_preview": args["content"][:1000],
    }


async def _config_write(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    path = Path(args["path"]).expanduser()
    if not _config_allowed(ctx.home, path):
        return _result(
            "config.write",
            Risk.R1_REVERSIBLE,
            False,
            "Ruta fuera de la allowlist de configuración.",
            error="path not allowed",
        )
    checkpoint_dir = ctx.state_dir / "checkpoints"
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = checkpoint_dir / f"{stamp}-{path.name}.bak"
    existed = path.is_file()
    if existed:
        shutil.copy2(path, backup)
    else:
        backup.write_text("")
    manifest = {
        "path": str(path),
        "backup": str(backup),
        "existed": existed,
        "sha256_before": hashlib.sha256(path.read_bytes() if existed else b"").hexdigest(),
    }
    (checkpoint_dir / f"{stamp}-{path.name}.json").write_text(json.dumps(manifest))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(args["content"])
    except OSError as exc:
        return _result(
            "config.write",
            Risk.R1_REVERSIBLE,
            False,
            f"No se pudo escribir {path}.",
            error=str(exc),
            data=manifest,
        )
    verified = path.read_text(errors="replace") == args["content"]
    return _result(
        "config.write",
        Risk.R1_REVERSIBLE,
        verified,
        f"{path} actualizado con backup en {backup}.",
        data=manifest,
        verified=verified,
    )


class ConfigRestoreArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    backup: Annotated[str, Field(max_length=512)]


async def _config_restore(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    backup = Path(args["backup"]).expanduser()
    manifest_path = backup.with_suffix(".json")
    if ctx.state_dir.resolve() not in backup.resolve().parents or not manifest_path.is_file():
        return _result(
            "config.restore",
            Risk.R1_REVERSIBLE,
            False,
            "Backup no reconocido.",
            error="unknown checkpoint",
        )
    manifest = json.loads(manifest_path.read_text())
    target = Path(manifest["path"])
    if manifest["existed"]:
        shutil.copy2(backup, target)
    else:
        target.unlink(missing_ok=True)
    return _result(
        "config.restore",
        Risk.R1_REVERSIBLE,
        True,
        f"{target} restaurado desde checkpoint.",
        data=manifest,
        verified=True,
    )


# --------------------------------------------------------------- storage/boot


async def _storage_disk_analysis(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    data: dict[str, Any] = {}
    lsblk = await ctx.executor.run("lsblk", ["-J", "-o", "NAME,SIZE,TYPE,FSTYPE,MOUNTPOINTS,MODEL"])
    if lsblk.ok:
        try:
            data["block_devices"] = json.loads(lsblk.stdout).get("blockdevices", [])
        except ValueError:
            data["lsblk_raw"] = lsblk.stdout[:2000]
    df = await ctx.executor.run("df", ["-h", "-x", "tmpfs", "-x", "devtmpfs"])
    if df.ok:
        data["filesystems"] = df.stdout.strip().splitlines()[:15]
    usage = await _files_disk_usage(ctx, {})
    data.update(usage.data)
    return _result("storage.disk_analysis", Risk.R0_READ, True, usage.summary, data=data)


async def _boot_diagnose(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    data: dict[str, Any] = {}
    state = await ctx.executor.run("systemctl", ["is-system-running"])
    data["system_state"] = state.stdout.strip() or "unknown"
    failed = await _service_list_failed(ctx, {})
    data["failed_units"] = failed.data.get("failed_units", [])
    errors = await _logs_boot_errors(ctx, {})
    data["boot_error_lines"] = errors.data.get("lines", [])[-15:]
    efi = await ctx.executor.run("efibootmgr", ["-v"])
    data["uefi"] = efi.ok
    if efi.ok:
        data["boot_order"] = [
            ln for ln in efi.stdout.splitlines() if ln.startswith(("BootOrder", "BootCurrent"))
        ][:4]
    return _result(
        "boot.diagnose",
        Risk.R0_READ,
        True,
        f"Sistema: {data['system_state']}; "
        f"{len(data['failed_units'])} unidades fallidas; "
        f"UEFI: {'sí' if data['uefi'] else 'no detectado'}.",
        data=data,
    )


class BackupArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Annotated[str, Field(max_length=512)]


async def _backup_create(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    source = Path(args["source"]).expanduser()
    if (
        ctx.home.resolve() not in source.resolve().parents
        and source.resolve() != ctx.home.resolve()
    ):
        return _result(
            "backup.create",
            Risk.R1_REVERSIBLE,
            False,
            "Solo se respalda dentro del home en el MVP.",
            error="source outside home",
        )
    if not source.exists():
        return _result(
            "backup.create", Risk.R1_REVERSIBLE, False, f"No existe {source}.", error="not found"
        )
    dest_dir = ctx.state_dir / "backups"
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    archive = dest_dir / f"{source.name}-{stamp}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(source, arcname=source.name)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    (archive.with_suffix(".sha256")).write_text(digest)
    return _result(
        "backup.create",
        Risk.R1_REVERSIBLE,
        True,
        f"Backup creado: {archive} ({round(archive.stat().st_size / 1e6, 2)} MB).",
        data={"archive": str(archive), "sha256": digest},
        verified=True,
    )


class BackupVerifyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    archive: Annotated[str, Field(max_length=512)]


async def _backup_verify(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    archive = Path(args["archive"]).expanduser()
    sidecar = archive.with_suffix(".sha256")
    if not archive.is_file() or not sidecar.is_file():
        return _result(
            "backup.verify",
            Risk.R0_READ,
            False,
            "Backup o checksum no encontrado.",
            error="not found",
        )
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    ok = digest == sidecar.read_text().strip()
    return _result(
        "backup.verify",
        Risk.R0_READ,
        ok,
        "Checksum del backup correcto." if ok else "Checksum NO coincide.",
        data={"sha256": digest},
        verified=ok,
    )


# --------------------------------------------------------------------- registry


def build_registry() -> dict[str, Tool]:
    tools = [
        Tool(
            "system.info",
            "Información del sistema: distro, kernel, RAM, uptime.",
            Risk.R0_READ,
            NoArgs,
            _system_info,
        ),
        Tool(
            "system.resources",
            "Uso de CPU/RAM/swap/disco y procesos que más consumen.",
            Risk.R0_READ,
            NoArgs,
            _system_resources,
        ),
        Tool(
            "logs.query",
            "Errores recientes del journal, opcionalmente de un servicio.",
            Risk.R0_READ,
            LogsQueryArgs,
            _logs_query,
        ),
        Tool(
            "logs.boot_errors",
            "Errores del arranque actual.",
            Risk.R0_READ,
            NoArgs,
            _logs_boot_errors,
        ),
        Tool(
            "service.status",
            "Estado de un servicio systemd (ej. cups.service).",
            Risk.R0_READ,
            UnitArgs,
            _service_status,
        ),
        Tool(
            "service.list_failed",
            "Servicios/unidades systemd fallidas.",
            Risk.R0_READ,
            NoArgs,
            _service_list_failed,
        ),
        Tool("service.logs", "Últimos logs de un servicio.", Risk.R0_READ, UnitArgs, _service_logs),
        Tool(
            "service.restart",
            "Reinicia un servicio y verifica que quede activo.",
            Risk.R1_REVERSIBLE,
            UnitArgs,
            _service_action("restart", True),
            privileged=True,
            reversible="Se puede volver a detener/reiniciar.",
        ),
        Tool(
            "service.start",
            "Arranca un servicio y verifica que quede activo.",
            Risk.R1_REVERSIBLE,
            UnitArgs,
            _service_action("start", True),
            privileged=True,
            reversible="Se puede detener después.",
        ),
        Tool(
            "service.stop",
            "Detiene un servicio y verifica que quede inactivo.",
            Risk.R1_REVERSIBLE,
            UnitArgs,
            _service_action("stop", False),
            privileged=True,
            reversible="Se puede volver a arrancar.",
        ),
        Tool(
            "service.enable",
            "Habilita un servicio al arranque.",
            Risk.R1_REVERSIBLE,
            UnitArgs,
            _service_action("enable", None),
            privileged=True,
            reversible="Se puede deshabilitar.",
        ),
        Tool(
            "service.disable",
            "Deshabilita un servicio al arranque.",
            Risk.R1_REVERSIBLE,
            UnitArgs,
            _service_action("disable", None),
            privileged=True,
            reversible="Se puede volver a habilitar.",
        ),
        Tool(
            "package.search",
            "Busca paquetes por nombre.",
            Risk.R0_READ,
            PackageSearchArgs,
            _package_search,
        ),
        Tool(
            "package.info",
            "¿Está instalado este paquete? ¿Qué versión hay?",
            Risk.R0_READ,
            PackageArgs,
            _package_info,
        ),
        Tool(
            "package.install",
            "Instala un paquete (simulación previa, verificación con dpkg).",
            Risk.R2_IMPACTING,
            PackageArgs,
            _package_action("install", Risk.R2_IMPACTING),
            privileged=True,
            reversible="Se puede desinstalar.",
            preview=_package_install_preview,
        ),
        Tool(
            "package.remove",
            "Desinstala un paquete (simulación previa obligatoria).",
            Risk.R3_DESTRUCTIVE,
            PackageArgs,
            _package_action("remove", Risk.R3_DESTRUCTIVE),
            privileged=True,
            reversible="Se puede reinstalar, sin su configuración si se purgó.",
            preview=_package_remove_preview,
        ),
        Tool(
            "package.update_index",
            "Actualiza el índice de paquetes (apt update).",
            Risk.R1_REVERSIBLE,
            NoArgs,
            _package_update_index,
            privileged=True,
        ),
        Tool(
            "package.upgradable",
            "Lista paquetes con actualización disponible.",
            Risk.R0_READ,
            NoArgs,
            _package_upgradable,
        ),
        Tool(
            "network.status",
            "Estado de red: interfaces, gateway, DNS, internet.",
            Risk.R0_READ,
            NoArgs,
            _network_status,
        ),
        Tool(
            "network.dns_test",
            "Comprueba si DNS resuelve.",
            Risk.R0_READ,
            NoArgs,
            _network_dns_test,
        ),
        Tool(
            "network.restart",
            "Reinicia NetworkManager y verifica conectividad.",
            Risk.R1_REVERSIBLE,
            NoArgs,
            _network_restart,
            privileged=True,
            reversible="La red vuelve sola tras el reinicio.",
        ),
        Tool("network.wifi_scan", "Redes wifi visibles.", Risk.R0_READ, NoArgs, _wifi_scan),
        Tool(
            "network.wifi_connect",
            "Conecta a una red wifi ya conocida (sin contraseñas).",
            Risk.R2_IMPACTING,
            WifiConnectArgs,
            _wifi_connect,
            privileged=True,
            reversible="Se puede volver a la red anterior.",
        ),
        Tool(
            "audio.status",
            "Dispositivos de audio, salida por defecto, volumen/mute.",
            Risk.R0_READ,
            NoArgs,
            _audio_status,
        ),
        Tool(
            "audio.set_default",
            "Cambia la salida de audio por defecto (id de wpctl status).",
            Risk.R1_REVERSIBLE,
            AudioDefaultArgs,
            _audio_set_default,
            reversible="Se puede volver al dispositivo anterior.",
        ),
        Tool(
            "audio.set_volume",
            "Ajusta el volumen de la salida por defecto (0-100).",
            Risk.R1_REVERSIBLE,
            AudioVolumeArgs,
            _audio_set_volume,
        ),
        Tool(
            "audio.unmute",
            "Quita el silencio de la salida por defecto.",
            Risk.R1_REVERSIBLE,
            NoArgs,
            _audio_unmute,
        ),
        Tool(
            "audio.restart",
            "Reinicia PipeWire/WirePlumber del usuario y verifica.",
            Risk.R1_REVERSIBLE,
            NoArgs,
            _audio_restart,
            reversible="El audio vuelve tras el reinicio.",
        ),
        Tool(
            "files.disk_usage",
            "Uso de disco y directorios del home que más ocupan.",
            Risk.R0_READ,
            NoArgs,
            _files_disk_usage,
        ),
        Tool(
            "files.large_files",
            "Archivos grandes en el home.",
            Risk.R0_READ,
            LargeFilesArgs,
            _files_large_files,
        ),
        Tool(
            "files.cleanup_candidates",
            "Cachés y papelera que se pueden liberar, con tamaños.",
            Risk.R0_READ,
            NoArgs,
            _files_cleanup_candidates,
        ),
        Tool(
            "files.delete",
            "Borra SOLO rutas de la lista segura (~/.cache, papelera).",
            Risk.R3_DESTRUCTIVE,
            DeleteArgs,
            _files_delete,
            reversible="No reversible: es caché/papelera.",
            preview=_files_delete_preview,
        ),
        Tool(
            "config.read",
            "Lee un archivo de configuración de la allowlist.",
            Risk.R0_READ,
            ConfigReadArgs,
            _config_read,
        ),
        Tool(
            "config.write",
            "Escribe configuración con backup previo y verificación.",
            Risk.R1_REVERSIBLE,
            ConfigWriteArgs,
            _config_write,
            reversible="config.restore revierte al backup.",
            preview=_config_write_preview,
        ),
        Tool(
            "config.restore",
            "Restaura un checkpoint de configuración anterior.",
            Risk.R1_REVERSIBLE,
            ConfigRestoreArgs,
            _config_restore,
        ),
        Tool(
            "storage.disk_analysis",
            "Discos, particiones y uso de filesystems.",
            Risk.R0_READ,
            NoArgs,
            _storage_disk_analysis,
        ),
        Tool(
            "boot.diagnose",
            "Diagnóstico de arranque: estado, fallos, errores, UEFI.",
            Risk.R0_READ,
            NoArgs,
            _boot_diagnose,
        ),
        Tool(
            "backup.create",
            "Backup tar.gz verificable de una ruta del home.",
            Risk.R1_REVERSIBLE,
            BackupArgs,
            _backup_create,
        ),
        Tool(
            "backup.verify",
            "Verifica el checksum de un backup creado por ARES.",
            Risk.R0_READ,
            BackupVerifyArgs,
            _backup_verify,
        ),
    ]
    return {tool.name: tool for tool in tools}


REGISTRY: dict[str, Tool] = build_registry()
_BY_MODEL_NAME: dict[str, Tool] = {tool.model_name: tool for tool in REGISTRY.values()}


def tool_schemas() -> list[dict[str, Any]]:
    return [tool.schema() for tool in REGISTRY.values()]


def resolve_tool(name: str) -> Tool | None:
    return REGISTRY.get(name) or _BY_MODEL_NAME.get(name)
