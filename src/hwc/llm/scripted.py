"""Deterministic LLM for tests and offline demos."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

from ..errors import LLMError
from .base import ChatMessage, Completion, Usage, estimate_tokens

SEPARATOR = "---8<---"


class ScriptedLLM:
    model_id = "scripted"

    def __init__(self, responses: Iterable[str] | Callable[[Sequence[ChatMessage]], str]) -> None:
        self._fn = responses if callable(responses) else None
        self._it = None if callable(responses) else iter(list(responses))
        self.calls: list[list[ChatMessage]] = []

    def complete(
        self,
        messages: Sequence[ChatMessage],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        seed: int | None = None,
    ) -> Completion:
        self.calls.append(list(messages))
        if self._fn is not None:
            text = self._fn(messages)
        else:
            try:
                text = next(self._it)  # type: ignore[arg-type]
            except StopIteration:
                raise LLMError("scripted LLM: script exhausted (more calls than responses)") from None
        usage = Usage(
            prompt_tokens=estimate_tokens("".join(m.content for m in messages)),
            completion_tokens=estimate_tokens(text),
        )
        return Completion(text=text, usage=usage, model=self.model_id)


def load_script(path: Path) -> list[str]:
    """.json -> list of strings; anything else -> responses separated by a `---8<---` line."""
    raw = Path(path).read_text(encoding="utf-8")
    if str(path).endswith(".json"):
        data = json.loads(raw)
        if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
            raise LLMError("script JSON must be a list of strings")
        return data
    return [part.strip("\n") for part in raw.split(f"\n{SEPARATOR}\n")]