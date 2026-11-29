from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

import httpx

from ..errors import LLMError
from ._http import post_json
from .base import ChatMessage, Completion, Usage


class OllamaClient:
    def __init__(
        self,
        model: str,
        host: str = "http://localhost:11434",
        temperature: float = 0.2,
        num_ctx: int = 16384,
        timeout_s: float = 600.0,
        max_retries: int = 2,
        max_tokens: int | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self.model_id = model
        self.host = host.rstrip("/")
        self.temperature = temperature
        self.num_ctx = num_ctx
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.max_tokens = max_tokens
        self._client = client or httpx.Client()

    def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        seed: int | None = None,
    ) -> Completion:
        options: dict[str, Any] = {
            "temperature": self.temperature if temperature is None else temperature,
            "num_ctx": self.num_ctx,
        }
        if seed is not None:
            options["seed"] = seed
        mt = max_tokens or self.max_tokens
        if mt:
            options["num_predict"] = mt
        payload = {
            "model": self.model_id,
            "messages": [m.model_dump() for m in messages],
            "stream": False,
            "options": options,
        }
        t0 = time.monotonic()
        data = post_json(
            self._client,
            f"{self.host}/api/chat",
            payload,
            {"Content-Type": "application/json"},
            max_retries=self.max_retries,
            timeout_s=self.timeout_s,
        )
        try:
            text = data["message"]["content"]
        except (KeyError, TypeError) as e:
            raise LLMError(f"unexpected Ollama response: {str(data)[:300]}") from e
        return Completion(
            text=text,
            usage=Usage(
                prompt_tokens=int(data.get("prompt_eval_count", 0)),
                completion_tokens=int(data.get("eval_count", 0)),
            ),
            model=self.model_id,
            latency_s=time.monotonic() - t0,
            finish_reason=data.get("done_reason"),
        )