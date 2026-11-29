"""Optional fabrication stage: export Gerbers/drill from the verified board with kicad-cli.

Never gates correctness (it runs after verification). Failures are surfaced as caveats
by the engine, not as design failures.
"""

from __future__ import annotations

from pathlib import Path

from ...core.plugin import PhysicalStage
from ...core.toolchain import ToolRunner
from ...core.types import DesignSource, ExportedArtifact
from ...spec.base import SpecBase

_KINDS = {
    ".gbr": "gerber",
    ".gtl": "gerber",
    ".gbl": "gerber",
    ".gts": "gerber",
    ".gbs": "gerber",
    ".gto": "gerber",
    ".gbo": "gerber",
    ".gko": "gerber",
    ".gm1": "gerber",
    ".drl": "drill",
    ".xln": "drill",
    ".pos": "pick-and-place",
    ".csv": "pick-and-place",
}


class FabricationStage(PhysicalStage):
    name = "fabrication"

    def available(self, runner: ToolRunner) -> str | None:
        return None if runner.has("kicad-cli") else "kicad-cli not found (pacman -S kicad)"

    def run(
        self, spec: SpecBase, design: DesignSource, outdir: Path, runner: ToolRunner
    ) -> list[ExportedArtifact]:
        boards = sorted(outdir.rglob("*.kicad_pcb"))
        if not boards:
            return []
        board = boards[0]
        fab = outdir / "fab"
        fab.mkdir(parents=True, exist_ok=True)
        for argv in (
            ["kicad-cli", "pcb", "export", "gerbers", "--output", str(fab), str(board)],
            ["kicad-cli", "pcb", "export", "drill", "--output", str(fab), str(board)],
        ):
            r = runner.run(argv, cwd=outdir, timeout_s=600)
            if r.returncode != 0:
                raise RuntimeError(f"{' '.join(argv[:4])} failed:\n" + r.output[-1200:])
        arts: list[ExportedArtifact] = []
        for p in sorted(fab.rglob("*")):
            if not p.is_file():
                continue
            rel = str(p.relative_to(outdir))
            arts.append(
                ExportedArtifact(
                    path=rel,
                    kind=_KINDS.get(p.suffix.lower(), "fabrication"),
                    description="Fabrication output (Gerber/drill/pick-and-place)",
                )
            )
        return arts
