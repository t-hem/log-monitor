"""Model clients (MOD-4): one interface, swappable through settings.

OpenRouter and a local llama.cpp server both speak the OpenAI chat
completions API, so one client covers both; ``provider`` only changes the
defaults (base URL, key variable) and a few request extras. Anything else
OpenAI-compatible (vLLM, Ollama's /v1, LM Studio) works as
``openai_compatible`` with a ``base_url``.

A different kind of backend only has to implement ``ModelClient``.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from typing import Any, Protocol

import httpx

from log_monitor.config import ModelConfig


class ModelError(Exception):
    """The call failed: unreachable, HTTP error, or no content."""


@dataclass
class ModelReply:
    text: str
    model: str  # what actually served it, when the server says
    latency_ms: int
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0  # prompt tokens the server reused from its cache, when it says


class ModelClient(Protocol):
    @property
    def name(self) -> str: ...

    async def complete(
        self, messages: list[dict[str, str]], schema: dict[str, Any] | None, slot: int | None = None
    ) -> ModelReply: ...

    async def aclose(self) -> None: ...


class OpenAICompatibleClient:
    def __init__(self, cfg: ModelConfig, transport: httpx.AsyncBaseTransport | None = None):
        if not cfg.model:
            raise ModelError("model.model is not set (for example a model id on OpenRouter)")
        self.cfg = cfg
        headers = {}
        key_env = cfg.resolved_key_env()
        if key_env:
            key = os.environ.get(key_env, "")
            if not key:
                raise ModelError(f"{key_env} is not set (environment or .env.secrets next to the config)")
            headers["Authorization"] = f"Bearer {key}"
        if cfg.provider == "openrouter":
            headers["X-Title"] = "log-monitor"
        self._http = httpx.AsyncClient(
            base_url=cfg.resolved_base_url(),
            headers=headers,
            timeout=cfg.timeout_seconds,
            transport=transport,
        )

    @property
    def name(self) -> str:
        return f"{self.cfg.provider}:{self.cfg.model}"

    async def complete(
        self, messages: list[dict[str, str]], schema: dict[str, Any] | None, slot: int | None = None
    ) -> ModelReply:
        body: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": messages,
            "temperature": self.cfg.temperature,
            "max_tokens": self.cfg.max_tokens,
            **self.cfg.extra_body,
        }
        if self.cfg.provider == "openai_compatible":
            body.setdefault("cache_prompt", True)  # llama.cpp: reuse the slot's prompt cache
            if slot is not None:
                body["id_slot"] = slot
        if schema is not None and self.cfg.structured_output:
            # Grammar-constrained decoding (MOD-2): llama.cpp turns the schema
            # into a grammar; OpenRouter passes it to providers that support it.
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "window_report", "strict": True, "schema": schema},
            }
            if self.cfg.provider == "openrouter":
                # Only route to providers that honour response_format.
                body["provider"] = {"require_parameters": True}
        started = time.monotonic()
        try:
            resp = await self._http.post("/chat/completions", json=body)
        except httpx.HTTPError as exc:
            raise ModelError(f"{self.name}: request failed: {exc}") from exc
        latency_ms = int((time.monotonic() - started) * 1000)
        if resp.status_code != 200:
            raise ModelError(f"{self.name}: HTTP {resp.status_code}: {_error_detail(resp)}")
        try:
            payload = resp.json()
        except json.JSONDecodeError as exc:
            raise ModelError(f"{self.name}: response is not JSON") from exc
        if isinstance(payload, dict) and payload.get("error"):
            raise ModelError(f"{self.name}: {_error_detail(resp)}")
        try:
            text = payload["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise ModelError(f"{self.name}: response has no message content") from exc
        if not text.strip():
            raise ModelError(f"{self.name}: empty reply")
        usage = payload.get("usage") or {}
        return ModelReply(
            text=text,
            model=str(payload.get("model") or self.cfg.model),
            latency_ms=latency_ms,
            input_tokens=int(usage.get("prompt_tokens") or 0),
            output_tokens=int(usage.get("completion_tokens") or 0),
            cached_tokens=_cached_tokens(payload),
        )

    async def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None, slot: int | None = None
    ) -> dict[str, Any]:
        """One chat completion with tools, for the wake handler. Returns the
        assistant message (content and/or tool_calls)."""
        body: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": messages,
            "temperature": self.cfg.temperature,
            "max_tokens": self.cfg.max_tokens,
            **self.cfg.extra_body,
        }
        if tools:
            body["tools"] = tools
        if self.cfg.provider == "openai_compatible":
            body.setdefault("cache_prompt", True)
            if slot is not None:
                body["id_slot"] = slot
        try:
            resp = await self._http.post("/chat/completions", json=body)
        except httpx.HTTPError as exc:
            raise ModelError(f"{self.name}: request failed: {exc}") from exc
        if resp.status_code != 200:
            raise ModelError(f"{self.name}: HTTP {resp.status_code}: {_error_detail(resp)}")
        try:
            message = resp.json()["choices"][0]["message"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ModelError(f"{self.name}: response has no message") from exc
        message.pop("reasoning_content", None)  # thinking is not sent back
        return message

    async def aclose(self) -> None:
        await self._http.aclose()


def _error_detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return resp.text[:300]
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err)
        if err:
            return str(err)
    return str(body)[:300]


def make_client(cfg: ModelConfig) -> ModelClient:
    return OpenAICompatibleClient(cfg)


def _cached_tokens(payload: dict) -> int:
    """llama.cpp: timings.cache_n; OpenAI/OpenRouter: usage.prompt_tokens_details.cached_tokens."""
    try:
        t = payload.get("timings") or {}
        if "cache_n" in t:
            return int(t["cache_n"] or 0)
        details = (payload.get("usage") or {}).get("prompt_tokens_details") or {}
        return int(details.get("cached_tokens") or 0)
    except (TypeError, ValueError):
        return 0
