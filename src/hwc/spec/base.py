"""Domain-agnostic spec envelope. SACRED: field names/semantics here are a public contract."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator


class StrictModel(BaseModel):
    """Unknown keys are errors: the LLM (or a typo) cannot smuggle in invented fields."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Meta(StrictModel):
    status: Literal["draft", "approved"] = "approved"
    source: Literal["human", "nl"] = "human"
    nl_prompt: str = ""
    author: str = ""


class Objective(StrictModel):
    metric: str
    direction: Literal["minimize", "maximize"] = "minimize"
    weight: float = Field(1.0, gt=0)
    target: float | None = None  # reaching all targets can stop optimization early


class Optimization(StrictModel):
    objectives: list[Objective] = Field(default_factory=list)
    max_iterations: int = Field(6, ge=0, le=100)
    min_relative_improvement: float = Field(0.01, ge=0, lt=1)
    patience: int = Field(2, ge=1)
    stop_when_targets_met: bool = True


class SpecBase(StrictModel):
    schema_version: Literal["1"] = "1"
    name: str
    domain: str
    description: str = ""
    seed: int = 1
    meta: Meta = Field(default_factory=Meta)
    optimization: Optimization = Field(default_factory=Optimization)

    @field_validator("schema_version", mode="before")
    @classmethod
    def _coerce_version(cls, v: Any) -> Any:
        return str(v)

    def canonical_json(self) -> str:
        return json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))

    def digest(self) -> str:
        return hashlib.sha256(self.canonical_json().encode()).hexdigest()

    def to_yaml(self) -> str:
        return yaml.safe_dump(self.model_dump(mode="json"), sort_keys=False, allow_unicode=True)