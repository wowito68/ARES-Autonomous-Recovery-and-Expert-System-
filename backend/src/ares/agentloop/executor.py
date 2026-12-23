# ruff: noqa: ASYNC109  # intentional: bounded local filesystem ops / timeout API
"""Allowlisted command execution and the privileged-broker boundary.

No shell is ever involved. Tools ask for a *named* binary from a closed
allowlist with an argv list built by code; model-supplied strings only ever
arrive as single argv elements after strict validation in the tool layer.

Privileged operations go through ``ares-broker`` (a tiny root service on a
Unix socket, see ``broker.py``) when its socket is present. When ARES itself
runs as root (VM/rescue) they execute directly. Otherwise the tool returns a
structured ``broker_unavailable`` error instead of silently failing or
escalating through sudo.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

# Closed allowlist: logical name -> candidate absolute paths.
ALLOWED_BINARIES: dict[str, tuple[str, ...]] = {
    "systemctl": ("/usr/bin/systemctl", "/bin/systemctl"),
    "journalctl": ("/usr/bin/journalctl", "/bin/journalctl"),
    "apt-get": ("/usr/bin/apt-get",),
    "apt-cache": ("/usr/bin/apt-cache",),
    "dpkg-query": ("/usr/bin/dpkg-query",),
    "dpkg": ("/usr/bin/dpkg",),
    "nmcli": ("/usr/bin/nmcli",),
    "ip": ("/usr/sbin/ip", "/sbin/ip", "/usr/bin/ip"),
    "ping": ("/usr/bin/ping", "/bin/ping"),
    "wpctl": ("/usr/bin/wpctl",),
    "pactl": ("/usr/bin/pactl",),
    "lsblk": ("/usr/bin/lsblk", "/bin/lsblk"),
    "df": ("/usr/bin/df", "/bin/df"),
    "du": ("/usr/bin/du", "/usr/bin/du"),
    "ps": ("/usr/bin/ps", "/bin/ps"),
    "efibootmgr": ("/usr/bin/efibootmgr", "/usr/sbin/efibootmgr"),
    "systemd-analyze": ("/usr/bin/systemd-analyze",),
    "loginctl": ("/usr/bin/loginctl",),
}

MAX_OUTPUT_CHARS = 8_000
_SANITIZED_ENV = {
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
    "DEBIAN_FRONTEND": "noninteractive",
    "SYSTEMD_PAGER": "cat",
    "PAGER": "cat",
}


@dataclass(slots=True)
class CommandResult:
    argv: list[str]
    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    timed_out: bool = False
    unavailable: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.unavailable

    def output_tail(self, lines: int = 40) -> str:
        text = (self.stdout or "") + (("\n" + self.stderr) if self.stderr else "")
        return "\n".join(text.strip().splitlines()[-lines:])


def resolve_binary(name: str) -> str | None:
    for candidate in ALLOWED_BINARIES.get(name, ()):
        if Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which(name)
    # Only accept PATH hits that land in a system directory.
    if found and Path(found).parent.as_posix() in {"/usr/bin", "/bin", "/usr/sbin", "/sbin"}:
        return found
    return None


class CommandRunner(Protocol):
    async def run(
        self, binary: str, args: list[str], *, timeout: float = 30.0
    ) -> CommandResult: ...


class LocalCommandRunner:
    """Executes allowlisted binaries directly (no shell)."""

    async def run(self, binary: str, args: list[str], *, timeout: float = 30.0) -> CommandResult:
        if binary not in ALLOWED_BINARIES:
            return CommandResult(
                argv=[binary, *args],
                returncode=None,
                unavailable=True,
                stderr=f"binary not in allowlist: {binary}",
            )
        path = resolve_binary(binary)
        if path is None:
            return CommandResult(
                argv=[binary, *args],
                returncode=None,
                unavailable=True,
                stderr=f"binary not installed: {binary}",
            )
        argv = [path, *args]
        started = time.monotonic()
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=dict(_SANITIZED_ENV, HOME=os.environ.get("HOME", "/root")),
            )
        except OSError as exc:
            return CommandResult(argv=argv, returncode=None, unavailable=True, stderr=str(exc))
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            timed_out = False
        except TimeoutError:
            proc.kill()
            out, err = await proc.communicate()
            timed_out = True
        return CommandResult(
            argv=argv,
            returncode=proc.returncode,
            stdout=out.decode("utf-8", "replace")[:MAX_OUTPUT_CHARS],
            stderr=err.decode("utf-8", "replace")[:MAX_OUTPUT_CHARS],
            duration_ms=int((time.monotonic() - started) * 1000),
            timed_out=timed_out,
        )


@dataclass(frozen=True, slots=True)
class Grant:
    """One-use authorization bound to exact tool + arguments."""

    token: str
    tool: str
    args_hash: str
    expires_at: float

    @staticmethod
    def issue(tool: str, arguments: dict[str, Any], *, ttl_seconds: float = 120.0) -> Grant:
        digest = hashlib.sha256(
            json.dumps(arguments, sort_keys=True, default=str).encode()
        ).hexdigest()
        return Grant(
            token=uuid.uuid4().hex,
            tool=tool,
            args_hash=digest,
            expires_at=time.time() + ttl_seconds,
        )

    def matches(self, tool: str, arguments: dict[str, Any]) -> bool:
        digest = hashlib.sha256(
            json.dumps(arguments, sort_keys=True, default=str).encode()
        ).hexdigest()
        return self.tool == tool and self.args_hash == digest and time.time() < self.expires_at


@dataclass(slots=True)
class Executor:
    """Routes commands: user-level locally, privileged via broker/root."""

    runner: CommandRunner = field(default_factory=LocalCommandRunner)
    broker_socket: Path = Path("/run/ares/broker.sock")
    _used_grants: set[str] = field(default_factory=set)

    async def run(self, binary: str, args: list[str], *, timeout: float = 30.0) -> CommandResult:
        return await self.runner.run(binary, args, timeout=timeout)

    async def run_privileged(
        self,
        binary: str,
        args: list[str],
        *,
        tool: str,
        arguments: dict[str, Any],
        timeout: float = 120.0,
    ) -> CommandResult:
        """Execute a privileged command through the broker boundary.

        A fresh one-use grant is minted per invocation (policy and any user
        confirmation already happened in the loop). The broker re-validates
        the allowlist; here we additionally refuse grant reuse.
        """

        grant = Grant.issue(tool, arguments)
        if grant.token in self._used_grants:  # pragma: no cover - uuid collision guard
            return CommandResult(
                argv=[binary, *args], returncode=None, unavailable=True, stderr="grant already used"
            )
        self._used_grants.add(grant.token)

        if self.broker_socket.exists():
            return await self._via_broker(binary, args, grant=grant, timeout=timeout)
        if os.geteuid() == 0:
            return await self.runner.run(binary, args, timeout=timeout)
        return CommandResult(
            argv=[binary, *args],
            returncode=None,
            unavailable=True,
            stderr=(
                "broker_unavailable: ares-broker no está corriendo "
                f"(socket {self.broker_socket} ausente) y ARES no corre como root. "
                "Instala el servicio ares-broker (ver docs/agent-loop-mvp.md)."
            ),
        )

    async def _via_broker(
        self, binary: str, args: list[str], *, grant: Grant, timeout: float
    ) -> CommandResult:
        payload = (
            json.dumps(
                {
                    "binary": binary,
                    "args": args,
                    "tool": grant.tool,
                    "args_hash": grant.args_hash,
                    "token": grant.token,
                    "expires_at": grant.expires_at,
                    "timeout": timeout,
                }
            ).encode()
            + b"\n"
        )
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(self.broker_socket)), timeout=5
            )
            writer.write(payload)
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), timeout=timeout + 10)
            writer.close()
            data = json.loads(line.decode())
        except (OSError, TimeoutError, ValueError) as exc:
            return CommandResult(
                argv=[binary, *args],
                returncode=None,
                unavailable=True,
                stderr=f"broker error: {exc}",
            )
        return CommandResult(
            argv=[binary, *args],
            returncode=data.get("returncode"),
            stdout=str(data.get("stdout", ""))[:MAX_OUTPUT_CHARS],
            stderr=str(data.get("stderr", ""))[:MAX_OUTPUT_CHARS],
            duration_ms=int(data.get("duration_ms", 0)),
            timed_out=bool(data.get("timed_out", False)),
            unavailable=bool(data.get("unavailable", False)),
        )
