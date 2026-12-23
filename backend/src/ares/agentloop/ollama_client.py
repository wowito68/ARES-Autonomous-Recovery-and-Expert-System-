"""Ollama chat client with structured tool calling (loopback only)."""

from __future__ import annotations

import json
from typing import Any, Protocol

import httpx

from ares.agentloop.models import ModelReply, ToolCall


class ModelError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ChatModel(Protocol):
    async def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]
    ) -> ModelReply: ...


class OllamaToolClient:
    """Talks to a local Ollama, sending tools and accepting tool_calls.

    Model selection: the configured model (default ``qwen3:8b``); if it is
    not installed but the fallback (``qwen3:4b``) is, the fallback is used
    and reported. Nothing is downloaded implicitly.
    """

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:11434",
        model: str = "qwen3:8b",
        fallback_model: str = "qwen3:4b",
        timeout: float = 600.0,
        num_ctx: int = 8192,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.fallback_model = fallback_model
        self.timeout = timeout
        # 8k context keeps the KV cache small enough for qwen3:4b on
        # 8 GB machines while fitting the tool catalog; raise it via
        # ARES_AI_NUM_CTX on bigger hardware.
        self.num_ctx = max(2048, num_ctx)
        self._transport = transport
        self._resolved_model: str | None = None

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(self.timeout, connect=3.0),
            trust_env=False,
            follow_redirects=False,
            headers={"User-Agent": "ARES/agent-loop"},
            transport=self._transport,
        )

    async def installed_models(self) -> tuple[str, ...]:
        try:
            async with self._client() as client:
                response = await client.get("/api/tags")
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, OSError, ValueError) as exc:
            raise ModelError("runtime_unavailable") from exc
        models = payload.get("models") if isinstance(payload, dict) else None
        if not isinstance(models, list):
            return ()
        return tuple(
            item["name"]
            for item in models
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        )

    async def resolve_model(self) -> str:
        if self._resolved_model:
            return self._resolved_model
        installed = await self.installed_models()
        if self.model in installed:
            self._resolved_model = self.model
        elif self.fallback_model in installed:
            self._resolved_model = self.fallback_model
        else:
            raise ModelError(
                f"model_missing: instala uno con `ollama pull {self.model}` "
                f"(o el ligero `ollama pull {self.fallback_model}`)"
            )
        return self._resolved_model

    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> ModelReply:
        model = await self.resolve_model()
        request = {
            "model": model,
            "messages": messages,
            "tools": tools,
            "stream": False,
            "think": False,
            "keep_alive": "10m",
            "options": {"temperature": 0.2, "num_ctx": self.num_ctx, "num_predict": 1024},
        }
        try:
            async with self._client() as client:
                response = await client.post("/api/chat", json=request)
        except (httpx.HTTPError, OSError) as exc:
            raise ModelError("runtime_unavailable") from exc
        if response.status_code == 404:
            raise ModelError("model_missing")
        try:
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ModelError("invalid_response") from exc
        return parse_ollama_reply(payload, model=model)


def parse_ollama_reply(payload: Any, *, model: str = "") -> ModelReply:
    if not isinstance(payload, dict) or not isinstance(payload.get("message"), dict):
        raise ModelError("invalid_response")
    message = payload["message"]
    content = message.get("content") or ""
    if not isinstance(content, str):
        raise ModelError("invalid_response")
    # qwen3 híbrido a veces vuelca su razonamiento en content pese a
    # think=False (validado con qwen3:4b real): quédate con lo posterior
    # al cierre del bloque de pensamiento, nunca lo muestres al usuario.
    had_think_close = "</think>" in content
    if had_think_close:
        content = content.rsplit("</think>", 1)[1]
    elif content.lstrip().startswith("<think>"):
        content = ""
    calls: list[ToolCall] = []
    for raw in message.get("tool_calls") or []:
        if not isinstance(raw, dict):
            continue
        raw_function = raw.get("function")
        function: dict[str, Any] = raw_function if isinstance(raw_function, dict) else raw
        name = function.get("name")
        arguments = function.get("arguments")
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except ValueError:
                arguments = {"_unparsed": arguments}
        if isinstance(name, str) and isinstance(arguments, dict):
            calls.append(ToolCall(name=name, arguments=arguments))
    if calls and not had_think_close:
        # Junto a tool_calls, el content sin cierre de pensamiento es el
        # razonamiento filtrado (en inglés); la acción se muestra en vivo,
        # el preámbulo no aporta y ensucia historial y UI.
        content = ""
    def _count(key: str) -> int | None:
        value = payload.get(key)
        return value if isinstance(value, int) and value >= 0 else None

    return ModelReply(
        content=content.strip(),
        tool_calls=tuple(calls),
        model=str(payload.get("model") or model),
        prompt_tokens=_count("prompt_eval_count"),
        response_tokens=_count("eval_count"),
    )
