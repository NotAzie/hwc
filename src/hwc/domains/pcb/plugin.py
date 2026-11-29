"""PCB domain: atopile source -> compiled netlist -> KiCad ERC/DRC -> fabrication outputs."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

from ...core.plugin import Gate, HardwareDomainPlugin, Oracle, OracleContext, PhysicalStage
from ...core.toolchain import ToolRunner, ToolStatus, probe
from ...core.types import DesignSource, ExportedArtifact, VerificationReport
from ...errors import FormatError
from ...llm.extract import extract_code
from ...spec.base import SpecBase
from . import prompts
from .gates import (
    Artifacts,
    BoardRulesGate,
    BuildGate,
    ConnectivityGate,
    DRCGate,
    ERCGate,
    NetlistGate,
    SourceGate,
    discover,
)
from .oracle import PCBOracle
from .physical import FabricationStage
from .spec import PCBSpec


class PCBPlugin(HardwareDomainPlugin):
    name = "pcb"
    title = "PCB (atopile .ato -> netlist -> KiCad ERC/DRC -> Gerbers)"
    spec_model = PCBSpec
    metrics = frozenset(
        {
            "board_area_mm2",
            "board_width_mm",
            "board_height_mm",
            "copper_layers",
            "components",
            "nets",
            "pins_connected",
            "drc_violations",
            "erc_violations",
        }
    )
    code_langs = ("ato", "atopile")

    # ---- spec ------------------------------------------------------------------------------
    def spec_authoring_guide(self) -> str:
        return prompts.authoring_guide()

    # ---- generation ------------------------------------------------------------------------
    def system_prompt(self, spec: SpecBase) -> str:
        return prompts.SYSTEM_PCB

    def render_spec(self, spec: SpecBase) -> str:
        assert isinstance(spec, PCBSpec)
        return prompts.render_spec(spec)

    def primary_filename(self, spec: SpecBase) -> str:
        return "main.ato"

    def design_request(self, spec: SpecBase) -> str:
        return (
            "Write the complete `main.ato` now: a single ```ato fenced block containing the whole "
            "file and nothing else. Do not include ato.yaml; the harness generates it. Instance "
            "names, nets and pins must match the specification exactly."
        )

    def extract_design(self, text: str, spec: SpecBase, base: DesignSource | None = None) -> DesignSource:
        pat = re.compile(rf"\bmodule\s+{re.escape(spec.name)}\s*:")
        try:
            code = extract_code(text, self.code_langs, pat)
        except FormatError as e:
            raise FormatError(f"{e}. The file must contain `module {spec.name}:`.") from e
        if not pat.search(code):
            raise FormatError(f"the extracted code does not declare `module {spec.name}:`")
        return DesignSource(files={"main.ato": code.rstrip() + "\n"}, primary="main.ato")

    # ---- verification ----------------------------------------------------------------------
    def build_oracle(self, spec: SpecBase, ctx: OracleContext) -> Oracle:
        assert isinstance(spec, PCBSpec)
        return PCBOracle(spec)

    def gates(self, spec: SpecBase) -> list[Gate]:
        return [
            SourceGate(),
            BuildGate(),
            NetlistGate(),
            ConnectivityGate(),
            ERCGate(),
            DRCGate(),
            BoardRulesGate(),
        ]

    # ---- output ----------------------------------------------------------------------------
    def export(
        self,
        spec: SpecBase,
        design: DesignSource,
        report: VerificationReport,
        outdir: Path,
        oracle: Oracle,
        runner: ToolRunner,
    ) -> list[ExportedArtifact]:
        assert isinstance(spec, PCBSpec)
        root = Path(report.workdir) if report.workdir else None
        project = root / "build" / "project" if root else None
        arts: list[ExportedArtifact] = []

        def put(src: Path | None, rel: str, kind: str, desc: str) -> None:
            if src is None or not Path(src).is_file():
                return
            dest = outdir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
            arts.append(ExportedArtifact(path=rel, kind=kind, description=desc))

        if project is not None and project.is_dir():
            put(project / "ato.yaml", "pcb/ato.yaml", "project", "atopile project manifest")
            for rel in sorted(design.files):
                put(project / rel, f"pcb/{rel}", "pcb-source", "Verified atopile source")
            found: Artifacts = discover(project)
            put(found.netlist, f"pcb/{found.netlist.name}" if found.netlist else "", "netlist",
                "Compiled netlist used for verification")
            put(found.bom, "pcb/bom.csv", "bom", "Bill of materials")
            put(found.bom_json, "pcb/bom.json", "bom", "Bill of materials (JSON)")
            put(found.board, f"pcb/{found.board.name}" if found.board else "", "pcb", "KiCad board")
            put(found.schematic, f"pcb/{found.schematic.name}" if found.schematic else "", "schematic",
                "KiCad schematic (when the toolchain emits one)")
        else:  # verified netlist-only run: still ship the source
            for rel, text in design.files.items():
                dest = outdir / "pcb" / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(text, encoding="utf-8")
                arts.append(ExportedArtifact(path=f"pcb/{rel}", kind="pcb-source", description="Verified atopile source"))
        if root is not None:
            put(root / "erc" / "erc.json", "reports/erc.json", "erc-report", "KiCad ERC report (JSON)")
            put(root / "drc" / "drc.json", "reports/drc.json", "drc-report", "KiCad DRC report (JSON)")
        return arts

    def physical_stages(self) -> list[PhysicalStage]:
        return [FabricationStage()]

    # ---- environment -----------------------------------------------------------------------
    def doctor(self, runner: ToolRunner) -> list[ToolStatus]:
        return [
            probe(runner, "ato", ["--version"], required=True, hint="uv tool install atopile"),
            probe(runner, "kicad-cli", ["--version"], required=True, hint="pacman -S kicad"),
        ]
