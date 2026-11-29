"""OpenAI-compatible chat client (OpenAI, vLLM, llama.cpp server, LM Studio, OpenRouter...)."""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

import httpx

from ..errors import LLMError
from ._http import post_json
from .base import ChatMessage, Completion, Usage


class OpenAICompatClient:
    def __init__(
        self,
        model: str,
        base_url: str = "https://api.openai.com/v1",
        api_key: str | None = None,
        temperature: float = 0.2,
        timeout_s: float = 600.0,
        max_retries: int = 3,
        max_tokens: int | None = None,
        extra_body: dict[str, Any] | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self.model_id = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.temperature = temperature
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.max_tokens = max_tokens
        self.extra_body = extra_body or {}
        self._client = client or httpx.Client()

    def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        seed: int | None = None,
    ) -> Completion:
        payload: dict[str, Any] = {
            "model": self.model_id,
            "messages": [m.model_dump() for m in messages],
            "temperature": self.temperature if temperature is None else temperature,
            **self.extra_body,
        }
        mt = max_tokens or self.max_tokens
        if mt:
            payload["max_tokens"] = mt
        if seed is not None:
            payload["seed"] = seed
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        t0 = time.monotonic()
        data = post_json(
            self._client,
            f"{self.base_url}/chat/completions",
            payload,
            headers,
            max_retries=self.max_retries,
            timeout_s=self.timeout_s,
        )
        try:
            choice = data["choices"][0]
            text = choice["message"].get("content") or ""
        except (KeyError, IndexError, TypeError) as e:
            raise LLMError(f"unexpected response shape: {str(data)[:300]}") from e
        u = data.get("usage") or {}
        return Completion(
            text=text,
            usage=Usage(
                prompt_tokens=int(u.get("prompt_tokens", 0)),
                completion_tokens=int(u.get("completion_tokens", 0)),
            ),
            model=self.model_id,
            latency_s=time.monotonic() - t0,
            finish_reason=choice.get("finish_reason"),
        )