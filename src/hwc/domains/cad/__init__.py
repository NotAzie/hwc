"""3D mechanical CAD domain: REGISTERED HOOK (planned, not implemented)."""

from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import ConfigDict

from ...core.plugin import PlannedDomainPlugin
from ...core.toolchain import ToolRunner, ToolStatus, probe
from ...spec.base import SpecBase


class CADSpec(SpecBase):
    model_config = ConfigDict(extra="allow")
    domain: Literal["cad"] = "cad"


class CADPlugin(PlannedDomainPlugin):
    name = "cad"
    title = "Mechanical CAD (build123d -> STEP -> CalculiX FEA)"
    spec_model = CADSpec
    metrics = frozenset({"mass_g", "max_von_mises_mpa", "safety_factor", "volume_mm3"})
    plan: ClassVar[str] = (
        "Source language: build123d (Python). Oracle: dimensional/volumetric assertions + load cases from the spec. "
        "Gates: execute build123d in the sandbox -> watertight/valid solid -> STEP export -> mesh (gmsh) -> CalculiX "
        "static analysis vs. stress/deflection limits. Export: .step, .stl, FEA report."
    )

    def doctor(self, runner: ToolRunner) -> list[ToolStatus]:
        return [probe(runner, "ccx", ["-v"], required=False, hint="pacman -S calculix-ccx (AUR)"),
                probe(runner, "gmsh", ["--version"], required=False, hint="pacman -S gmsh")]