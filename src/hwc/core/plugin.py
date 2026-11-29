"""THE plugin contract. SACRED: HardwareDomainPlugin, Gate, Oracle, PhysicalStage."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from ..errors import DomainNotImplemented
from ..llm.base import ChatMessage
from ..spec.base import SpecBase
from .toolchain import ToolRunner, ToolStatus
from .types import DesignSource, Diagnostic, ExportedArtifact, GateResult, Phase, VerificationReport


class Oracle(ABC):
    """Opaque, domain-defined source of truth for 'correct' (golden model, reference data...)."""

    @abstractmethod
    def fingerprint(self) -> str: ...

    @abstractmethod
    def describe(self) -> dict[str, Any]: ...

    @abstractmethod
    def assurance(self) -> tuple[list[str], list[str]]:
        """(claims, caveats) about how trustworthy this oracle itself is."""


@dataclass
class OracleContext:
    ask: Callable[[Sequence[ChatMessage], str], str]  # budget- and ledger-accounted LLM call
    workdir: Path
    max_repairs: int
    record: Callable[[str, dict[str, Any]], Any]


@dataclass
class GateContext:
    spec: SpecBase
    design: DesignSource
    oracle: Oracle
    workdir: Path
    runner: ToolRunner
    phase: Phase
    seed: int
    iteration: int
    shared: dict[str, Any] = field(default_factory=dict)  # gates hand artifacts to later gates

    @property
    def src_dir(self) -> Path:
        return self.workdir / "src"

    def gate_dir(self, name: str) -> Path:
        d = self.workdir / name
        d.mkdir(parents=True, exist_ok=True)
        return d


class Gate(ABC):
    """A hard verification gate. The engine runs gates in order and stops at the first failure."""

    name: ClassVar[str]

    @abstractmethod
    def run(self, ctx: GateContext) -> GateResult: ...


class PhysicalStage(ABC):
    """Optional post-verification stage (place & route, DRC, FEA...). Must never gate correctness."""

    name: ClassVar[str]

    @abstractmethod
    def available(self, runner: ToolRunner) -> str | None:
        """None if runnable, else a human-readable reason it is not."""

    @abstractmethod
    def run(
        self, spec: SpecBase, design: DesignSource, outdir: Path, runner: ToolRunner
    ) -> list[ExportedArtifact]: ...


class HardwareDomainPlugin(ABC):
    name: ClassVar[str]
    title: ClassVar[str] = ""
    spec_model: ClassVar[type[SpecBase]]
    metrics: ClassVar[frozenset[str]] = frozenset()  # metric names usable in optimization objectives
    code_langs: ClassVar[tuple[str, ...]] = ()  # fence languages for the generated source
    implemented: ClassVar[bool] = True

    # ---- spec ------------------------------------------------------------------------------
    def validate_spec(self, spec: SpecBase) -> list[Diagnostic]:
        out: list[Diagnostic] = []
        for o in spec.optimization.objectives:
            if o.metric not in self.metrics:
                out.append(
                    Diagnostic(
                        gate="spec",
                        code="unknown_metric",
                        message=f"objective metric '{o.metric}' is not provided by domain "
                        f"'{self.name}' (available: {sorted(self.metrics)})",
                    )
                )
        return out

    @abstractmethod
    def spec_authoring_guide(self) -> str:
        """System prompt (cheat-sheet + example) for the NL -> Spec front-end."""

    # ---- generation ------------------------------------------------------------------------
    @abstractmethod
    def system_prompt(self, spec: SpecBase) -> str: ...

    @abstractmethod
    def render_spec(self, spec: SpecBase) -> str:
        """Canonical text rendering of the *validated* spec shown to the design LLM."""

    @abstractmethod
    def primary_filename(self, spec: SpecBase) -> str: ...

    def design_request(self, spec: SpecBase) -> str:
        lang = self.code_langs[0] if self.code_langs else ""
        return (
            f"Write the complete design. Reply with a single ```{lang} fenced block "
            f"containing the whole file ({self.primary_filename(spec)}) and nothing else."
        )

    @abstractmethod
    def extract_design(self, text: str, spec: SpecBase, base: DesignSource | None = None) -> DesignSource:
        """Parse a full-file model reply into a DesignSource; raise FormatError if unusable."""

    # ---- verification ----------------------------------------------------------------------
    @abstractmethod
    def build_oracle(self, spec: SpecBase, ctx: OracleContext) -> Oracle:
        """Build the isolated oracle. Must use ONLY the spec (never any design source)."""

    @abstractmethod
    def gates(self, spec: SpecBase) -> list[Gate]: ...

    # ---- output ----------------------------------------------------------------------------
    @abstractmethod
    def export(
        self,
        spec: SpecBase,
        design: DesignSource,
        report: VerificationReport,
        outdir: Path,
        oracle: Oracle,
        runner: ToolRunner,
    ) -> list[ExportedArtifact]: ...

    def physical_stages(self) -> list[PhysicalStage]:
        return []

    # ---- environment -----------------------------------------------------------------------
    @abstractmethod
    def doctor(self, runner: ToolRunner) -> list[ToolStatus]: ...

    def tool_versions(self, runner: ToolRunner) -> dict[str, str]:
        return {s.name: (s.version or "present") if s.found else "missing" for s in self.doctor(runner)}


class PlannedDomainPlugin(HardwareDomainPlugin):
    """Base for registered-but-unimplemented domains: documents the plan, fails loudly if used."""

    implemented: ClassVar[bool] = False
    plan: ClassVar[str] = ""

    def _nope(self) -> Any:
        raise DomainNotImplemented(f"domain '{self.name}' is planned, not implemented.\n{self.plan}")

    def spec_authoring_guide(self) -> str:
        return self._nope()

    def system_prompt(self, spec: SpecBase) -> str:
        return self._nope()

    def render_spec(self, spec: SpecBase) -> str:
        return self._nope()

    def primary_filename(self, spec: SpecBase) -> str:
        return self._nope()

    def extract_design(self, text: str, spec: SpecBase, base: DesignSource | None = None) -> DesignSource:
        return self._nope()

    def build_oracle(self, spec: SpecBase, ctx: OracleContext) -> Oracle:
        return self._nope()

    def gates(self, spec: SpecBase) -> list[Gate]:
        return self._nope()

    def export(self, spec, design, report, outdir, oracle, runner):  # type: ignore[no-untyped-def]
        return self._nope()