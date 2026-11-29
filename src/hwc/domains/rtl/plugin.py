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
from .gates import ConstraintGate, InterfaceGate, LintGate, NetlistSimGate, RTLSimGate, SynthGate
from .oracle import RTLOracle, build_rtl_oracle
from .physical import OpenLaneStage
from .spec import RTLSpec
from .stimulus import write_stim_file
from .testbench import render_testbench


class RTLPlugin(HardwareDomainPlugin):
    name = "rtl"
    title = "Digital RTL (Verilog -> iverilog/verilator -> yosys [-> OpenLane 2])"
    spec_model = RTLSpec
    metrics = frozenset({"cells", "flops", "comb_cells", "logic_depth"})
    code_langs = ("verilog", "systemverilog", "v", "sv")

    # spec / prompts
    def spec_authoring_guide(self) -> str:
        return prompts.authoring_guide()

    def system_prompt(self, spec: SpecBase) -> str:
        return prompts.SYSTEM_RTL

    def render_spec(self, spec: SpecBase) -> str:
        assert isinstance(spec, RTLSpec)
        return prompts.render_spec(spec)

    def primary_filename(self, spec: SpecBase) -> str:
        return f"{spec.name}.v"

    def extract_design(self, text: str, spec: SpecBase, base: DesignSource | None = None) -> DesignSource:
        pat = re.compile(rf"\bmodule\s+{re.escape(spec.name)}\b[\s\S]*\bendmodule\b")
        try:
            code = extract_code(text, self.code_langs, pat)
        except FormatError as e:
            raise FormatError(f"{e}. The file must contain `module {spec.name}` ... `endmodule`.") from e
        fn = self.primary_filename(spec)
        return DesignSource(files={fn: code.rstrip() + "\n"}, primary=fn)

    # verification
    def build_oracle(self, spec: SpecBase, ctx: OracleContext) -> Oracle:
        assert isinstance(spec, RTLSpec)
        return build_rtl_oracle(spec, ctx)

    def gates(self, spec: SpecBase) -> list[Gate]:
        return [LintGate(), InterfaceGate(), RTLSimGate(), SynthGate(), ConstraintGate(), NetlistSimGate()]

    # output
    def export(
        self, spec: SpecBase, design: DesignSource, report: VerificationReport, outdir: Path,
        oracle: Oracle, runner: ToolRunner,
    ) -> list[ExportedArtifact]:
        assert isinstance(spec, RTLSpec) and isinstance(oracle, RTLOracle)
        arts: list[ExportedArtifact] = []

        def put(rel: str, text: str | None, kind: str, desc: str, src: Path | None = None) -> None:
            p = outdir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            if src is not None:
                if not src.exists():
                    return
                shutil.copyfile(src, p)
            else:
                p.write_text(text or "", encoding="utf-8")
            arts.append(ExportedArtifact(path=rel, kind=kind, description=desc))

        for rel, text in design.files.items():
            put(f"rtl/{rel}", text, "rtl", "Verified synthesizable RTL")
        vd = Path(report.workdir) if report.workdir else None
        if vd:
            put(f"netlist/{spec.name}_netlist.v", None, "netlist", "Yosys generic gate-level netlist", vd / "synth" / "netlist.v")
            put("netlist/stat.json", None, "synth-stats", "Yosys cell statistics", vd / "synth" / "stat.json")
        cycles = oracle.cycles(spec.seed, spec.verification.acceptance_vectors)
        kit = outdir / "verify"
        kit.mkdir(parents=True, exist_ok=True)
        write_stim_file(spec, cycles, kit / "stim.txt")
        put(f"verify/{spec.name}_tb.v", render_testbench(spec, stim_file="stim.txt", n_cycles=len(cycles), with_params=True),
            "testbench", "Self-checking vector-driven testbench")
        arts.append(ExportedArtifact(path="verify/stim.txt", kind="vectors", description="Stimulus + golden expected values"))
        put("verify/golden_model.py", oracle.source + "\n", "golden-model", "LLM-authored Python reference model")
        put("verify/README.txt",
            f"Re-run:  iverilog -g2012 -o sim.vvp {spec.name}_tb.v ../rtl/{spec.name}.v && vvp -n sim.vvp\n"
            "Expect a line: HWC_RESULT checked=N failed=0 cycles=M\n", "doc", "How to re-run verification")
        return arts

    def physical_stages(self) -> list[PhysicalStage]:
        return [OpenLaneStage()]

    def doctor(self, runner: ToolRunner) -> list[ToolStatus]:
        return [
            probe(runner, "iverilog", ["-V"], required=True),
            probe(runner, "vvp", ["-V"], required=True),
            probe(runner, "yosys", ["-V"], required=True),
            probe(runner, "verilator", ["--version"], required=False, hint="recommended: stronger lint (pacman -S verilator)"),
            probe(runner, "docker", ["--version"], required=False, hint="only for the optional OpenLane stage"),
            probe(runner, "openlane", ["--version"], required=False, hint="pip install openlane (optional stage)"),
        ]