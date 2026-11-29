from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .errors import HWCError


class _Cfg(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LLMConfig(_Cfg):
    provider: Literal["ollama", "openai", "scripted"] = "ollama"
    model: str = "qwen2.5-coder:14b"
    base_url: str | None = None  # openai: any OpenAI-compatible server; ollama: host URL
    api_key_env: str = "OPENAI_API_KEY"
    temperature: float = 0.2
    timeout_s: float = 600.0
    num_ctx: int = 16384
    max_tokens: int | None = None
    script_path: str | None = None  # provider == "scripted"


class BudgetConfig(_Cfg):
    max_iterations: int = Field(12, ge=1)  # correctness-phase iterations
    token_cap: int = Field(400_000, ge=1000)  # total prompt+completion tokens, whole run
    wall_clock_s: float = Field(1800.0, gt=0)
    plateau_patience: int = Field(4, ge=1)  # consecutive non-improving iterations before stopping


class LoopConfig(_Cfg):
    patch_mode: bool = True
    format_retries: int = Field(2, ge=0)
    oracle_max_repairs: int = Field(3, ge=0)
    history_window: int = Field(3, ge=0)
    physical: bool = False


class HWCConfig(_Cfg):
    llm: LLMConfig = Field(default_factory=LLMConfig)
    oracle_llm: LLMConfig | None = None  # defaults to `llm`
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    loop: LoopConfig = Field(default_factory=LoopConfig)
    runs_dir: str = "runs"


def load_config(path: Path | None) -> HWCConfig:
    if path is None:
        return HWCConfig()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise HWCError(f"cannot read config '{path}': {e.strerror or e}") from e
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise HWCError(f"invalid TOML in config '{path}': {e}") from e
    try:
        return HWCConfig.model_validate(data)
    except ValidationError as e:
        raise HWCError(f"invalid config '{path}':\n{e}") from e