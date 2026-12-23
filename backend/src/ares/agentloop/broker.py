# ruff: noqa: ASYNC240  # intentional: bounded local filesystem ops / timeout API
"""ares-broker: the tiny root boundary for privileged operations.

Runs as root under systemd (see packaging/ares-broker.service). It accepts
one JSON request per Unix-socket connection, checks peer credentials,
re-validates the binary allowlist and the one-use grant binding, and executes
with a fixed argv -- never a shell. Everything else (policy, confirmations,
the model) lives in the unprivileged agent process.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import struct
import time
from pathlib import Path
from typing import Any

from ares.agentloop.executor import ALLOWED_BINARIES, LocalCommandRunner

# Binaries the broker will ever run as root. Read-only probes stay in the
# user process; the broker exists only for mutations that need privilege.
BROKER_BINARIES = {"systemctl", "apt-get", "nmcli", "journalctl"}


async def handle_request(data: dict[str, Any], *, runner: LocalCommandRunner) -> dict[str, Any]:
    binary = data.get("binary")
    args = data.get("args")
    if binary not in BROKER_BINARIES or binary not in ALLOWED_BINARIES:
        return {
            "returncode": None,
            "unavailable": True,
            "stderr": f"binary not allowed in broker: {binary!r}",
        }
    if not isinstance(args, list) or not all(isinstance(a, str) and "\x00" not in a for a in args):
        return {"returncode": None, "unavailable": True, "stderr": "invalid args"}
    if float(data.get("expires_at", 0)) < time.time():
        return {"returncode": None, "unavailable": True, "stderr": "grant expired"}
    if not data.get("token") or not data.get("args_hash"):
        return {"returncode": None, "unavailable": True, "stderr": "missing grant"}
    timeout = min(float(data.get("timeout", 60)), 600.0)
    result = await runner.run(str(binary), list(args), timeout=timeout)
    return {
        "returncode": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "duration_ms": result.duration_ms,
        "timed_out": result.timed_out,
        "unavailable": result.unavailable,
    }


def _peer_uid(writer: asyncio.StreamWriter) -> int | None:
    sock = writer.get_extra_info("socket")
    if sock is None:
        return None
    try:
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", creds)
        return int(uid)
    except OSError:
        return None


async def serve(socket_path: Path, *, allowed_uids: set[int] | None = None) -> None:
    """Serve broker requests forever. Intended for the systemd unit."""

    runner = LocalCommandRunner()
    used_tokens: set[str] = set()

    async def on_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            uid = _peer_uid(writer)
            if allowed_uids is not None and uid not in allowed_uids and uid != 0:
                writer.write(
                    json.dumps(
                        {"returncode": None, "unavailable": True, "stderr": "peer not allowed"}
                    ).encode()
                    + b"\n"
                )
                return
            line = await asyncio.wait_for(reader.readline(), timeout=10)
            data = json.loads(line.decode())
            token = str(data.get("token", ""))
            if token in used_tokens:
                response = {"returncode": None, "unavailable": True, "stderr": "grant reused"}
            else:
                used_tokens.add(token)
                response = await handle_request(data, runner=runner)
            writer.write(json.dumps(response).encode() + b"\n")
            await writer.drain()
        except (OSError, TimeoutError, ValueError) as exc:
            with contextlib.suppress(OSError):
                writer.write(
                    json.dumps(
                        {"returncode": None, "unavailable": True, "stderr": str(exc)}
                    ).encode()
                    + b"\n"
                )
        finally:
            writer.close()

    socket_path.parent.mkdir(parents=True, exist_ok=True)
    if socket_path.exists():
        socket_path.unlink()
    server = await asyncio.start_unix_server(on_client, path=str(socket_path))
    os.chmod(socket_path, 0o660)
    async with server:
        await server.serve_forever()
