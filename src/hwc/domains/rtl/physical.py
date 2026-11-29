"""Optional OpenLane 2 stage. EXPERIMENTAL / UNTESTED: written from OpenLane 2 docs, never run here."""

from __future__ import annotations

import json
from pathlib import Path

from ...core.plugin import PhysicalStage
from ...core.toolchain import ToolRunner
from ...core.types import DesignSource, ExportedArtifact
from ...spec.base import SpecBase
from .spec import RTLSpec


class OpenLaneStage(PhysicalStage):
    name = "openlane"

    def available(self, runner: ToolRunner) -> str | None:
        if not runner.has("docker"):
            return "docker not found"
        if not runner.has("openlane"):
            return "openlane CLI not found (pip install openlane)"
        return None

    def run(self, spec: SpecBase, design: DesignSource, outdir: Path, runner: ToolRunner) -> list[ExportedArtifact]:
        assert isinstance(spec, RTLSpec)
        work = outdir / "openlane"
        (work / "src").mkdir(parents=True, exist_ok=True)
        for rel, text in design.files.items():
            (work / "src" / rel).write_text(text, encoding="utf-8")
        clk = spec.interface.clock
        cfg = {
            "DESIGN_NAME": spec.name,
            "VERILOG_FILES": [f"dir::src/{rel}" for rel in design.files],
            "CLOCK_PORT": clk.name if clk else None,
            "CLOCK_PERIOD": clk.period_ns if clk else 10.0,
        }
        (work / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        r = runner.run(["openlane", "--dockerized", "config.json"], cwd=work, timeout_s=7200)
        if r.returncode != 0:
            raise RuntimeError("OpenLane failed:\n" + r.output[-1500:])
        arts = []
        for pat, kind in (("*.gds", "gds"), ("*.def", "def"), ("metrics.json", "ppa-metrics")):
            for p in work.rglob(pat):
                arts.append(ExportedArtifact(path=str(p.relative_to(outdir)), kind=kind, description="OpenLane 2 output"))
        return arts