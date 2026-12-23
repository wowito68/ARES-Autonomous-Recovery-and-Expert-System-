"""Core contracts for the model-driven ARES agent loop.

The local model decides *what* to do by emitting structured tool calls.
Code validates, classifies risk, executes with an allowlist and verifies.
Nothing in this package maps keywords to actions: that was the old design
that prevented ARES from ever behaving as an agent.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from typing import Any


class Risk(IntEnum):
    """Risk tier of a tool invocation."""

    R0_READ = 0
    R1_REVERSIBLE = 1
    R2_IMPACTING = 2
    R3_DESTRUCTIVE = 3

    @property
    def label(self) -> str:
        return {
            Risk.R0_READ: "lectura",
            Risk.R1_REVERSIBLE: "reversible",
            Risk.R2_IMPACTING: "impactante",
            Risk.R3_DESTRUCTIVE: "destructivo",
        }[self]


class AutonomyMode(StrEnum):
    OBSERVE = "observe"
    ASSISTED = "assisted"
    AUTONOMOUS = "autonomous"


class PolicyDecision(StrEnum):
    ALLOW = "allow"
    CONFIRM = "confirm"
    DENY = "deny"


@dataclass(frozen=True, slots=True)
class ToolCall:
    """One structured tool invocation proposed by the model."""

    name: str
    arguments: dict[str, Any]
    call_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


@dataclass(frozen=True, slots=True)
class ModelReply:
    """A model turn: either tool calls, a final answer, or both."""

    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    model: str = ""
    prompt_tokens: int | None = None
    response_tokens: int | None = None


@dataclass(slots=True)
class ToolResult:
    """Structured, model-facing result of executing one tool."""

    tool: str
    ok: bool
    summary: str
    data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    hint: str | None = None
    verified: bool | None = None
    risk: Risk = Risk.R0_READ
    duration_ms: int = 0

    def to_model_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "tool": self.tool,
            "ok": self.ok,
            "summary": self.summary,
            "data": self.data,
        }
        if self.error:
            payload["error"] = self.error
        if self.hint:
            payload["hint"] = self.hint
        if self.verified is not None:
            payload["verified"] = self.verified
        return payload


@dataclass(frozen=True, slots=True)
class AgentEvent:
    """One observable event of an agent run (UI, CLI, audit)."""

    type: str
    data: dict[str, Any] = field(default_factory=dict)
    at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type, "at": self.at, "data": self.data}


@dataclass(slots=True)
class ConfirmationRequest:
    """What the user is asked to approve, with plan/diff evidence."""

    tool: str
    arguments: dict[str, Any]
    risk: Risk
    summary: str
    preview: dict[str, Any] = field(default_factory=dict)
    reversible: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "arguments": self.arguments,
            "risk": int(self.risk),
            "risk_label": self.risk.label,
            "summary": self.summary,
            "preview": self.preview,
            "reversible": self.reversible,
        }


@dataclass(slots=True)
class AgentRunResult:
    objective: str
    mode: AutonomyMode
    answer: str
    steps: int
    tool_results: list[ToolResult] = field(default_factory=list)
    events: list[AgentEvent] = field(default_factory=list)
    stopped_reason: str = "completed"

    @property
    def mutations(self) -> int:
        return sum(1 for r in self.tool_results if r.ok and r.risk >= Risk.R1_REVERSIBLE)
