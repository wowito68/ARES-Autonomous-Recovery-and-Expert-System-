# ruff: noqa: ASYNC109  # intentional: bounded local filesystem ops / timeout API
"""Deterministic fake model + fake system for tests and the offline demo.

The fake model is *scripted*: it emits the tool calls a competent local
model should emit and reacts to tool results. It exists to prove the loop,
policy and tools work end to end without downloading a model. The real path
is OllamaToolClient with qwen3:8b/4b.
"""

from __future__ import annotations

import json
from typing import Any

from ares.agentloop.executor import CommandResult
from ares.agentloop.models import ModelReply, ToolCall


class ScriptedModel:
    """Replays a queue of replies; records every (messages, tools) it saw."""

    def __init__(self, replies: list[ModelReply]) -> None:
        self._replies = list(replies)
        self.calls: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = []

    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ModelReply:
        self.calls.append((list(messages), list(tools)))
        if self._replies:
            return self._replies.pop(0)
        return ModelReply(content="Listo.")


def call(name: str, **arguments: Any) -> ModelReply:
    return ModelReply(tool_calls=(ToolCall(name=name, arguments=arguments),))


def answer(text: str) -> ModelReply:
    return ModelReply(content=text)


class FakeSystemRunner:
    """A tiny simulated Debian machine with injectable faults.

    State: network up/down, installed packages, service states, audio.
    Command results mimic the real binaries closely enough for the tools.
    """

    def __init__(self) -> None:
        self.network_up = False
        self.installed: set[str] = {"cups", "pipewire"}
        self.services: dict[str, str] = {
            "cups.service": "failed",
            "NetworkManager.service": "inactive",
            "ssh.service": "active",
        }
        self.enabled: set[str] = {"ssh.service", "cups.service"}
        self.audio_muted = True
        self.audio_volume = 0
        self.executed: list[list[str]] = []

    async def run(self, binary: str, args: list[str], *, timeout: float = 30.0) -> CommandResult:
        self.executed.append([binary, *args])
        handler = getattr(self, f"_cmd_{binary.replace('-', '_')}", None)
        if handler is None:
            return CommandResult(
                argv=[binary, *args],
                returncode=None,
                unavailable=True,
                stderr=f"{binary}: not in fake system",
            )
        result: CommandResult = handler(args)
        return result

    # -- helpers ---------------------------------------------------------
    def _ok(self, binary: str, args: list[str], stdout: str = "") -> CommandResult:
        return CommandResult(argv=[binary, *args], returncode=0, stdout=stdout)

    def _fail(self, binary: str, args: list[str], stderr: str = "", code: int = 1) -> CommandResult:
        return CommandResult(argv=[binary, *args], returncode=code, stderr=stderr)

    # -- binaries --------------------------------------------------------
    def _cmd_ip(self, args: list[str]) -> CommandResult:
        if "-j" in args:
            addr = "192.168.1.42" if self.network_up else None
            ifaces = [
                {
                    "ifname": "wlan0",
                    "operstate": "UP" if self.network_up else "DOWN",
                    "addr_info": ([{"family": "inet", "local": addr}] if addr else []),
                }
            ]
            return self._ok("ip", args, json.dumps(ifaces))
        if self.network_up:
            return self._ok("ip", args, "default via 192.168.1.1 dev wlan0 proto dhcp\n")
        return self._ok("ip", args, "")

    def _cmd_ping(self, args: list[str]) -> CommandResult:
        return (
            self._ok("ping", args, "1 packets transmitted, 1 received")
            if self.network_up
            else self._fail("ping", args, "Destination Host Unreachable")
        )

    def _cmd_systemctl(self, args: list[str]) -> CommandResult:
        if args and args[0] == "--user":
            return self._ok("systemctl", args)
        if not args:
            return self._fail("systemctl", args)
        action = args[0]
        if action == "--failed":
            failed = [u for u, s in self.services.items() if s == "failed"]
            return self._ok(
                "systemctl", args, "\n".join(f"{u} loaded failed failed" for u in failed)
            )
        if action == "is-system-running":
            degraded = any(s == "failed" for s in self.services.values())
            return CommandResult(
                argv=["systemctl", *args],
                returncode=1 if degraded else 0,
                stdout="degraded" if degraded else "running",
            )
        unit = args[1] if len(args) > 1 else ""
        if action == "show":
            state = self.services.get(unit, "inactive")
            return self._ok(
                "systemctl",
                args,
                f"Id={unit}\nLoadState=loaded\nActiveState={state}\n"
                f"SubState={'running' if state == 'active' else 'dead'}\n"
                f"UnitFileState={'enabled' if unit in self.enabled else 'disabled'}\n"
                "ExecMainStatus=0\n",
            )
        if action == "is-active":
            state = self.services.get(unit, "inactive")
            return CommandResult(
                argv=["systemctl", *args], returncode=0 if state == "active" else 3, stdout=state
            )
        if action == "is-enabled":
            enabled = unit in self.enabled
            return CommandResult(
                argv=["systemctl", *args],
                returncode=0 if enabled else 1,
                stdout="enabled" if enabled else "disabled",
            )
        if action in {"restart", "start"}:
            self.services[unit] = "active"
            if unit == "NetworkManager.service":
                self.network_up = True
            return self._ok("systemctl", args)
        if action == "stop":
            self.services[unit] = "inactive"
            return self._ok("systemctl", args)
        if action == "enable":
            self.enabled.add(unit)
            return self._ok("systemctl", args)
        if action == "disable":
            self.enabled.discard(unit)
            return self._ok("systemctl", args)
        return self._fail("systemctl", args, f"unknown action {action}")

    def _cmd_journalctl(self, args: list[str]) -> CommandResult:
        unit = args[args.index("-u") + 1] if "-u" in args else None
        if unit == "cups.service":
            return self._ok(
                "journalctl",
                args,
                "2026-12-23T00:00:01 host cupsd[1]: Unable to bind socket\n"
                "2026-12-23T00:00:02 host systemd[1]: cups.service failed\n",
            )
        return self._ok(
            "journalctl", args, "2026-12-23T00:00:01 host kernel: demo boot error line\n"
        )

    def _cmd_apt_cache(self, args: list[str]) -> CommandResult:
        if args and args[0] == "search":
            query = args[-1]
            return self._ok("apt-cache", args, f"{query} - demo package\n{query}-data - data\n")
        if args and args[0] == "policy":
            pkg = args[1]
            installed = "1.0" if pkg in self.installed else "(none)"
            return self._ok(
                "apt-cache", args, f"{pkg}:\n  Installed: {installed}\n  Candidate: 1.0\n"
            )
        return self._fail("apt-cache", args)

    def _cmd_dpkg_query(self, args: list[str]) -> CommandResult:
        pkg = args[-1]
        if pkg in self.installed:
            return self._ok("dpkg-query", args, "install ok installed 1.0")
        return self._fail("dpkg-query", args, f"dpkg-query: no packages found matching {pkg}")

    def _cmd_apt_get(self, args: list[str]) -> CommandResult:
        simulate = "-s" in args
        action = next((a for a in args if a in {"install", "remove", "update", "upgrade"}), "")
        pkg = args[-1] if action in {"install", "remove"} else ""
        if action == "update":
            return self._ok("apt-get", args, "Reading package lists... Done")
        if action == "upgrade":
            return self._ok("apt-get", args, "Inst demo-lib [1.0] (1.1 Debian:13/stable [amd64])\n")
        if simulate:
            verb = "Inst" if action == "install" else "Remv"
            return self._ok("apt-get", args, f"{verb} {pkg} (1.0 Debian:13/stable [amd64])\n")
        if action == "install":
            self.installed.add(pkg)
            return self._ok("apt-get", args, f"Setting up {pkg} (1.0) ...")
        if action == "remove":
            self.installed.discard(pkg)
            return self._ok("apt-get", args, f"Removing {pkg} (1.0) ...")
        return self._fail("apt-get", args)

    def _cmd_nmcli(self, args: list[str]) -> CommandResult:
        if "wifi" in args and "list" in args:
            return self._ok("nmcli", args, "CasaWifi:82:WPA2\nVecino:40:WPA2\n")
        if args[:2] == ["connection", "up"]:
            self.network_up = True
            self.services["NetworkManager.service"] = "active"
            return self._ok("nmcli", args, "Connection successfully activated")
        if "general" in args:
            return self._ok("nmcli", args, "connected" if self.network_up else "disconnected")
        return self._fail("nmcli", args)

    def _cmd_wpctl(self, args: list[str]) -> CommandResult:
        if args and args[0] == "status":
            mute = " [MUTED]" if self.audio_muted else ""
            return self._ok(
                "wpctl",
                args,
                "Audio\n Sinks:\n  *   51. Built-in Audio [vol: "
                f"{self.audio_volume / 100:.2f}]{mute}\n",
            )
        if args and args[0] == "set-mute":
            self.audio_muted = args[-1] == "1"
            return self._ok("wpctl", args)
        if args and args[0] == "set-volume":
            self.audio_volume = int(args[-1].rstrip("%"))
            return self._ok("wpctl", args)
        if args and args[0] == "set-default":
            return self._ok("wpctl", args)
        return self._fail("wpctl", args)

    def _cmd_df(self, args: list[str]) -> CommandResult:
        return self._ok(
            "df", args, "Filesystem Size Used Avail Use% Mounted on\n/dev/sda1 100G 60G 40G 60% /\n"
        )

    def _cmd_lsblk(self, args: list[str]) -> CommandResult:
        return self._ok(
            "lsblk",
            args,
            json.dumps(
                {
                    "blockdevices": [
                        {
                            "name": "sda",
                            "size": "100G",
                            "type": "disk",
                            "fstype": None,
                            "mountpoints": [None],
                            "model": "Demo SSD",
                        }
                    ]
                }
            ),
        )

    def _cmd_ps(self, args: list[str]) -> CommandResult:
        return self._ok("ps", args, "PID %CPU %MEM COMMAND\n1 0.1 0.2 systemd\n")

    def _cmd_efibootmgr(self, args: list[str]) -> CommandResult:
        return self._ok("efibootmgr", args, "BootCurrent: 0001\nBootOrder: 0001,0002\n")
