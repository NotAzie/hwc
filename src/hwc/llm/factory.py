from __future__ import annotations

import os
from pathlib import Path

from ..config import LLMConfig
from ..errors import LLMError
from .base import LLMClient
from .ollama import OllamaClient
from .openai_compat import OpenAICompatClient
from .scripted import ScriptedLLM, load_script


def make_llm(cfg: LLMConfig) -> LLMClient:
    if cfg.provider == "openai":
        return OpenAICompatClient(
            model=cfg.model,
            base_url=cfg.base_url or "https://api.openai.com/v1",
            api_key=os.environ.get(cfg.api_key_env),
            temperature=cfg.temperature,
            timeout_s=cfg.timeout_s,
            max_tokens=cfg.max_tokens,
        )
    if cfg.provider == "ollama":
        return OllamaClient(
            model=cfg.model,
            host=cfg.base_url or "http://localhost:11434",
            temperature=cfg.temperature,
            num_ctx=cfg.num_ctx,
            timeout_s=cfg.timeout_s,
            max_tokens=cfg.max_tokens,
        )
    if cfg.provider == "scripted":
        if not cfg.script_path:
            raise LLMError("provider 'scripted' needs --script / llm.script_path")
        return ScriptedLLM(load_script(Path(cfg.script_path)))
    raise LLMError(f"unknown provider {cfg.provider!r}")