"""Core data contracts shared by the engine, plugins, ledger and reports. SACRED shapes."""

from __future__ import annotations

import hashlib
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class Severity(str, Enum):
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


class Diagnostic(BaseModel):
    gate: str
    severity: Severity = Severity.ERROR
    code: str
    message: str
    location: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)

    def render(self) -> str:
        loc = f" [{self.location}]" if self.location else ""
        return f"{self.severity.value.upper()} {self.gate}/{self.code}{loc}: {self.message}"


class DesignSource(BaseModel):
    """The 'program' the LLM writes. For RTL: {'name.v': '...'}."""

    files: dict[str, str]
    primary: str

    def digest(self) -> str:
        h = hashlib.sha256()
        for k in sorted(self.files):
            h.update(k.encode())
            h.update(b"\0")
            h.update(self.files[k].encode())
            h.update(b"\0")
        return h.hexdigest()

    @property
    def primary_text(self) -> str:
        return self.files[self.primary]


class Phase(str, Enum):
    FEEDBACK = "feedback"  # visible seeds, shown to the repair loop
    ACCEPTANCE = "acceptance"  # hidden seed, larger; the only evidence that counts


class GateResult(BaseModel):
    gate: str
    passed: bool
    skipped: bool = False  # passed=True+skipped -> intentionally not run; passed=False+skipped -> not reached
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    metrics: dict[str, float] = Field(default_factory=dict)
    claims: list[str] = Field(default_factory=list)  # what this gate demonstrated
    caveats: list[str] = Field(default_factory=list)  # what it did NOT demonstrate
    failed_items: int = 0
    duration_s: float = 0.0

    @classmethod
    def ok(cls, gate: str, **kw: Any) -> "GateResult":
        return cls(gate=gate, passed=True, **kw)

    @classmethod
    def fail(
        cls, gate: str, diagnostics: list[Diagnostic], *, failed_items: int | None = None, **kw: Any
    ) -> "GateResult":
        errs = [d for d in diagnostics if d.severity == Severity.ERROR]
        n = failed_items if failed_items is not None else max(1, len(errs))
        return cls(gate=gate, passed=False, diagnostics=diagnostics, failed_items=n, **kw)

    @classmethod
    def not_run(cls, gate: str, reason: str) -> "GateResult":
        return cls(gate=gate, passed=False, skipped=True, caveats=[reason])

    @property
    def errors(self) -> list[Diagnostic]:
        return [d for d in self.diagnostics if d.severity == Severity.ERROR]


class VerificationReport(BaseModel):
    design_digest: str
    phase: Phase
    seed: int
    gates: list[GateResult]
    workdir: str | None = None

    @property
    def passed(self) -> bool:
        return bool(self.gates) and all(g.passed for g in self.gates)

    @property
    def failing(self) -> GateResult | None:
        return next((g for g in self.gates if not g.passed and not g.skipped), None)

    @property
    def metrics(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for g in self.gates:
            out.update(g.metrics)
        return out

    @property
    def claims(self) -> list[str]:
        return list(dict.fromkeys(c for g in self.gates if g.passed for c in g.claims))

    @property
    def caveats(self) -> list[str]:
        return list(dict.fromkeys(c for g in self.gates if g.passed for c in g.caveats))

    def progress_key(self) -> tuple[int, int]:
        """Higher is better: (#gates passed, -#issues in the first failing gate)."""
        done = sum(1 for g in self.gates if g.passed and not g.skipped)
        f = self.failing
        return (done, -(f.failed_items if f else 0))


class Attempt(BaseModel):
    iteration: int
    outcome: str
    summary: str = ""


class ExportedArtifact(BaseModel):
    path: str  # relative to the artifacts dir
    kind: str
    description: str = ""
    sha256: str = ""


class RunStatus(str, Enum):
    VERIFIED = "verified"
    FAILED = "failed"
    ABORTED = "aborted"


class StopReason(str, Enum):
    NO_OBJECTIVES = "no_objectives"
    TARGETS_MET = "targets_met"
    OPT_MAX_ITERATIONS = "opt_max_iterations"
    MAX_ITERATIONS = "max_iterations"
    PLATEAU = "plateau"
    TOKEN_CAP = "token_cap"
    WALL_CLOCK = "wall_clock"
    FORMAT_ERROR = "format_error"
    SPEC_INVALID = "spec_invalid"
    ENVIRONMENT = "environment"
    ORACLE_FAILED = "oracle_failed"
    LLM_ERROR = "llm_error"
    INTERNAL = "internal"


class RunResult(BaseModel):
    run_id: str
    status: RunStatus
    stop_reason: StopReason
    message: str = ""
    spec_digest: str
    design_digest: str | None = None
    metrics: dict[str, float] = Field(default_factory=dict)
    baseline_metrics: dict[str, float] = Field(default_factory=dict)
    score: float | None = None  # relative to baseline (1.0); lower is better
    iterations: int = 0
    llm_calls: int = 0
    tokens: int = 0
    elapsed_s: float = 0.0
    confidence: str = ""
    claims: list[str] = Field(default_factory=list)
    caveats: list[str] = Field(default_factory=list)
    artifacts: list[ExportedArtifact] = Field(default_factory=list)
    run_dir: str = ""