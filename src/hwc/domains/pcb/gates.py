"""PCB gates: source -> build -> netlist -> connectivity -> erc -> drc -> board_rules.

Hard gates mean what they say: a KiCad ERC/DRC violation fails the design and is fed
back as a concrete diagnostic. Gates only skip when the *spec* explicitly opts out
(`verification.require_erc/require_drc/require_layout`), never because a tool is
missing (that raises ToolMissingError and aborts the run as an environment problem).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ...core.plugin import Gate, GateContext
from ...core.types import Diagnostic, GateResult, Severity
from ...errors import EnvironmentProblem, ToolMissingError
from .kicad import (
    BoardMetrics,
    count_by_severity,
    parse_board,
    parse_board_netlist,
    parse_kicad_report,
    write_custom_rules,
)
from .netlist import Netlist, NetlistFormatError, load_netlist
from .oracle import PCBOracle
from .spec import PCBSpec


@dataclass
class Artifacts:
    netlist: Path | None = None
    board: Path | None = None
    bom: Path | None = None
    bom_json: Path | None = None
    schematic: Path | None = None


def discover(root: Path) -> Artifacts:
    root = Path(root)

    def first(patterns: tuple[str, ...]) -> Path | None:
        for pat in patterns:
            hits = sorted(p for p in root.rglob(pat) if p.is_file())
            if hits:
                return hits[0]
        return None

    return Artifacts(
        netlist=first((
            "build/**/*.netlist.json",
            "**/*.netlist.json",
            "build/**/netlist*.json",
            "**/netlist*.json",
            "build/**/*.net",
        )),
        # Prefer the project layout: DRC then runs beside the .kicad_pro so KiCad loads the
        # generated .kicad_dru custom rules. Atopile copies the same board into build/.
        board=first(("layout/**/*.kicad_pcb", "build/**/*.kicad_pcb", "**/*.kicad_pcb")),
        bom=first(("build/**/*bom*.csv", "**/*bom*.csv", "**/*.bom.csv")),
        bom_json=first(("build/**/*bom*.json", "**/*.bom.json")),
        schematic=first(("build/**/*.kicad_sch", "**/*.kicad_sch")),
    )


def _tail(text: str, n: int = 12) -> str:
    return "\n".join(text.strip().splitlines()[-n:])


def _ato_project(ctx: GateContext, spec: PCBSpec) -> Path:
    project = ctx.gate_dir("build") / "project"
    (project / "layout").mkdir(parents=True, exist_ok=True)
    (project / "ato.yaml").write_text(
        'requires-atopile: ">=0.10.0"\n'
        "\n"
        "paths:\n"
        '  src: "."\n'
        '  layout: "./layout"\n'
        "\n"
        "builds:\n"
        "  default:\n"
        f'    entry: "{ctx.design.primary}:{spec.name}"\n',
        encoding="utf-8",
    )
    for rel, text in ctx.design.files.items():
        dest = project / rel
        try:
            dest.relative_to(project)
        except ValueError:
            continue  # never let a design write outside the project
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
    return project


class SourceGate(Gate):
    """Cheap static evidence before invoking the compiler: names, instances, classes."""

    name = "source"

    def run(self, ctx: GateContext) -> GateResult:
        spec: PCBSpec = ctx.spec  # type: ignore[assignment]
        src = ctx.design.primary_text
        diags: list[Diagnostic] = []
        if not re.search(rf"\bmodule\s+{re.escape(spec.name)}\s*:", src):
            diags.append(
                Diagnostic(
                    gate=self.name,
                    code="module_missing",
                    message=(
                        f"the file must declare `module {spec.name}:`; found no such module "
                        f"in {ctx.design.primary}"
                    ),
                )
            )
        insts = {
            m.group(1): m.group(2).split(".")[-1]
            for m in re.finditer(r"^\s*([A-Za-z_]\w*)\s*=\s*new\s+([A-Za-z_][\w.]*)", src, re.M)
        }
        for comp in spec.components:
            got = insts.get(comp.instance)
            if got is None:
                diags.append(
                    Diagnostic(
                        gate=self.name,
                        code="component_missing",
                        message=(
                            f"expected `{comp.instance} = new {comp.part}`; the instance name is the "
                            "connectivity contract and must match the spec exactly"
                        ),
                    )
                )
            elif got != comp.part:
                diags.append(
                    Diagnostic(
                        gate=self.name,
                        code="component_class_mismatch",
                        message=(
                            f"'{comp.instance}' is instantiated as {got}, but the spec requires "
                            f"{comp.part}"
                        ),
                    )
                )
        metrics = {"source_lines": float(len(src.splitlines()))}
        if diags:
            return GateResult.fail(self.name, diags, metrics=metrics)
        return GateResult.ok(
            self.name,
            metrics=metrics,
            claims=[f"module `{spec.name}` and all {len(spec.components)} component instances are declared"],
        )


class BuildGate(Gate):
    name = "build"

    def run(self, ctx: GateContext) -> GateResult:
        spec: PCBSpec = ctx.spec  # type: ignore[assignment]
        project = _ato_project(ctx, spec)
        log = ctx.gate_dir(self.name) / "ato.log"
        r = ctx.runner.run(["ato", "build", "--verbose"], cwd=project, timeout_s=900)
        log.write_text(r.output, encoding="utf-8")
        if r.timed_out:
            return GateResult.fail(
                self.name,
                [Diagnostic(gate=self.name, code="ato_timeout", message="`ato build` timed out after 900s")],
            )
        low = r.output.lower()
        if "sign-in required" in low or "requires sign-in" in low:
            raise EnvironmentProblem(
                "atopile part picking requires an account on this version: run `ato auth login`, "
                "or use atopile 0.16+ (app.atopile.io). This is an environment problem, not a design bug."
            )
        if "picking" in low and ("name resolution" in low or "connection error" in low):
            raise EnvironmentProblem(
                "atopile could not reach the parts registry to pick components (network/DNS blocked). "
                "Provide a pre-picked layout or restore network access; this is not a design bug."
            )
        if r.returncode != 0:
            lines = [ln.strip() for ln in r.output.splitlines() if ln.strip()]
            errs = [ln for ln in lines if re.search(r"\berror\b", ln, re.I)]
            picked = (errs or lines)[-10:]
            return GateResult.fail(
                self.name,
                [
                    Diagnostic(
                        gate=self.name,
                        code="ato_build_failed",
                        message=(
                            "atopile rejected the design (exit "
                            f"{r.returncode}):\n" + "\n".join(picked)
                        ),
                    )
                ],
            )
        arts = discover(project)
        ctx.shared["project"] = project
        ctx.shared["artifacts"] = arts
        caveats: list[str] = []
        if arts.netlist is None:
            caveats.append(
                "`ato build` produced no netlist artifact (looked for *.netlist.json / *.net); "
                "the netlist gate will fail"
            )
        return GateResult.ok(
            self.name,
            claims=["atopile accepted the design (`ato build` succeeded)"],
            caveats=caveats,
        )


class NetlistGate(Gate):
    """Extract compiled connectivity from a netlist artifact, or from the board's pads.

    Real atopile builds apply the netlist to the KiCad layout and do not always emit a
    separate `.net`; the board's pads are then the authoritative connectivity.
    """

    name = "netlist"

    def run(self, ctx: GateContext) -> GateResult:
        project: Path | None = ctx.shared.get("project")
        arts: Artifacts | None = ctx.shared.get("artifacts")
        if arts is None and project is not None:
            arts = discover(project)
        if arts is None or (arts.netlist is None and arts.board is None):
            where = str(project) if project else "the project directory"
            return GateResult.fail(
                self.name,
                [
                    Diagnostic(
                        gate=self.name,
                        code="netlist_missing",
                        message=(
                            f"no compiled netlist or board found under {where}. The design cannot be "
                            "verified structurally. Ensure `ato build` produces the layout/netlist."
                        ),
                    )
                ],
            )
        source = arts.netlist
        parsed_from = "netlist"
        if source is None:
            source, parsed_from = arts.board, "board pads"
        try:
            netlist = load_netlist(source) if parsed_from == "netlist" else parse_board_netlist(source)
        except NetlistFormatError as e:
            return GateResult.fail(
                self.name,
                [Diagnostic(gate=self.name, code="netlist_unreadable", message=str(e))],
            )
        ctx.shared["netlist"] = netlist
        ctx.shared["connectivity_source"] = parsed_from
        return GateResult.ok(
            self.name,
            metrics={
                "netlist_nets": float(len(netlist.nets)),
                "netlist_components": float(len(netlist.components)),
                "netlist_pins": float(netlist.pin_count),
            },
            claims=[
                f"extracted connectivity from {parsed_from} ({Path(source).name}): "
                f"{len(netlist.nets)} nets, {netlist.pin_count} connected pads/pins"
            ],
        )


class ConnectivityGate(Gate):
    name = "connectivity"

    def run(self, ctx: GateContext) -> GateResult:
        spec: PCBSpec = ctx.spec  # type: ignore[assignment]
        netlist: Netlist | None = ctx.shared.get("netlist")
        if netlist is None:
            return GateResult.fail(
                self.name,
                [Diagnostic(gate=self.name, code="netlist_unavailable", message="no parsed netlist is available to compare")],
            )
        oracle: PCBOracle = ctx.oracle  # type: ignore[assignment]
        diags, metrics = oracle.check(netlist)
        errs = [d for d in diags if d.severity == Severity.ERROR]
        if errs:
            return GateResult.fail(self.name, diags, metrics=metrics, failed_items=len(errs))
        caveats = []
        if metrics.get("undeclared_nets"):
            caveats.append(
                f"{int(metrics['undeclared_nets'])} net(s) exist only in the compiled netlist and are not "
                "declared in the spec (allowed; set verification.exhaustive_nets to forbid)"
            )
        return GateResult.ok(
            self.name,
            metrics=metrics,
            claims=[
                f"all {len(spec.nets)} declared nets match the compiled connectivity; no shorts between declared nets"
            ],
            caveats=caveats,
        )


def _violation_diags(gate: str, violations: list) -> list[Diagnostic]:
    return [
        Diagnostic(gate=gate, code=v.type, message=v.render(), severity=Severity.ERROR)
        for v in violations[:8]
    ]


class ERCGate(Gate):
    name = "erc"

    def run(self, ctx: GateContext) -> GateResult:
        spec: PCBSpec = ctx.spec  # type: ignore[assignment]
        if not spec.verification.require_erc:
            return GateResult(
                gate=self.name,
                passed=True,
                skipped=True,
                caveats=["ERC disabled by spec (verification.require_erc: false)"],
            )
        arts: Artifacts = ctx.shared.get("artifacts") or Artifacts()
        oracle: PCBOracle = ctx.oracle  # type: ignore[assignment]
        netlist: Netlist | None = ctx.shared.get("netlist")

        if arts.schematic is not None:
            if not ctx.runner.has("kicad-cli"):
                raise ToolMissingError("kicad-cli", "pacman -S kicad")
            out = ctx.gate_dir(self.name) / "erc.json"
            r = ctx.runner.run(
                [
                    "kicad-cli", "sch", "erc",
                    "--format", "json",
                    "--output", str(out),
                    "--severity-all",
                    "--exit-code-violations",
                    str(arts.schematic),
                ],
                cwd=arts.schematic.parent,
                timeout_s=300,
            )
            (ctx.gate_dir(self.name) / "erc.log").write_text(r.output, encoding="utf-8")
            try:
                violations = parse_kicad_report(out.read_text(encoding="utf-8", errors="replace"))
            except (OSError, ValueError) as e:
                return GateResult.fail(
                    self.name,
                    [
                        Diagnostic(
                            gate=self.name,
                            code="report_unreadable",
                            message=(
                                f"kicad-cli ERC produced no readable JSON report ({e}). "
                                f"Exit {r.returncode}. Output:\n{_tail(r.output)}"
                            ),
                        )
                    ],
                )
            errors, warnings = count_by_severity(violations)
            metrics = {"erc_violations": float(len(errors))}
            if errors:
                return GateResult.fail(
                    self.name,
                    _violation_diags(self.name, errors),
                    metrics=metrics,
                    failed_items=len(errors),
                    caveats=[f"{len(warnings)} ERC warning(s) not shown"] if warnings else [],
                )
            if r.returncode not in (0, 5):
                return GateResult.fail(
                    self.name,
                    [
                        Diagnostic(
                            gate=self.name,
                            code="tool_error",
                            message=f"kicad-cli ERC exited {r.returncode}:\n{_tail(r.output)}",
                        )
                    ],
                )
            return GateResult.ok(
                self.name,
                metrics=metrics,
                claims=[f"KiCad ERC on {arts.schematic.name}: 0 errors ({len(warnings)} warning(s))"],
                caveats=["ERC was run on the schematic present in the build output"] if warnings else [],
            )

        # atopile publishes no .kicad_sch; run the spec-derived electrical rules instead.
        if netlist is None:
            return GateResult.fail(
                self.name,
                [Diagnostic(gate=self.name, code="netlist_unavailable", message="no parsed netlist for the electrical rule check")],
            )
        diags, metrics = oracle.electrical(netlist)
        errs = [d for d in diags if d.severity == Severity.ERROR]
        if errs:
            return GateResult.fail(self.name, diags, metrics=metrics, failed_items=len(errs))
        return GateResult.ok(
            self.name,
            metrics=metrics,
            claims=["spec-derived electrical rule check: every declared pin connected; power rails grounded"],
            caveats=[
                "atopile emits no KiCad schematic, so `kicad-cli sch erc` was not applicable; "
                "spec-derived electrical rules were used instead"
            ],
        )


class DRCGate(Gate):
    name = "drc"

    def run(self, ctx: GateContext) -> GateResult:
        spec: PCBSpec = ctx.spec  # type: ignore[assignment]
        if not spec.verification.require_drc:
            return GateResult(
                gate=self.name,
                passed=True,
                skipped=True,
                caveats=["DRC disabled by spec (verification.require_drc: false)"],
            )
        arts: Artifacts = ctx.shared.get("artifacts") or Artifacts()
        board = arts.board
        if board is None:
            if spec.verification.require_layout:
                return GateResult.fail(
                    self.name,
                    [
                        Diagnostic(
                            gate=self.name,
                            code="layout_missing",
                            message=(
                                "no .kicad_pcb layout was produced, so DRC cannot run. A PCB design must "
                                "produce a board (place/route it in KiCad or use atopile's layout step). "
                                "Set verification.require_layout: false only for netlist-only modules."
                            ),
                        )
                    ],
                )
            return GateResult(
                gate=self.name,
                passed=True,
                skipped=True,
                caveats=["no layout produced; DRC not run because verification.require_layout is false"],
            )
        if not ctx.runner.has("kicad-cli"):
            raise ToolMissingError("kicad-cli", "pacman -S kicad")

        gate_dir = ctx.gate_dir(self.name)
        caveats: list[str] = []
        try:
            write_custom_rules(board, spec.board)
        except OSError as e:
            caveats.append(f"could not write the spec's .kicad_dru rules next to the board: {e}")
        out = gate_dir / "drc.json"
        r = ctx.runner.run(
            [
                "kicad-cli", "pcb", "drc",
                "--format", "json",
                "--output", str(out),
                "--severity-all",
                "--exit-code-violations",
                str(board),
            ],
            cwd=board.parent,
            timeout_s=900,
        )
        (gate_dir / "drc.log").write_text(r.output, encoding="utf-8")
        try:
            violations = parse_kicad_report(out.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError) as e:
            return GateResult.fail(
                self.name,
                [
                    Diagnostic(
                        gate=self.name,
                        code="report_unreadable",
                        message=(
                            f"kicad-cli DRC produced no readable JSON report ({e}). "
                            f"Exit {r.returncode}. Output:\n{_tail(r.output)}"
                        ),
                    )
                ],
            )
        errors, warnings = count_by_severity(violations)
        metrics = {"drc_violations": float(len(errors)), "drc_warnings": float(len(warnings))}
        if errors:
            return GateResult.fail(
                self.name,
                _violation_diags(self.name, errors),
                metrics=metrics,
                failed_items=len(errors),
            )
        if r.returncode not in (0, 5):
            return GateResult.fail(
                self.name,
                [
                    Diagnostic(
                        gate=self.name,
                        code="tool_error",
                        message=f"kicad-cli DRC exited {r.returncode}:\n{_tail(r.output)}",
                    )
                ],
            )
        return GateResult.ok(
            self.name,
            metrics=metrics,
            claims=[
                f"KiCad PCB DRC: 0 errors ({len(warnings)} warning(s)); spec clearance, track width and "
                "drill limits enforced via generated .kicad_dru"
            ],
            caveats=caveats,
        )


class BoardRulesGate(Gate):
    name = "board_rules"

    def run(self, ctx: GateContext) -> GateResult:
        spec: PCBSpec = ctx.spec  # type: ignore[assignment]
        arts: Artifacts = ctx.shared.get("artifacts") or Artifacts()
        if arts.board is None:
            return GateResult(
                gate=self.name,
                passed=True,
                skipped=True,
                caveats=["no layout produced; board geometry checks not run"],
            )
        try:
            m: BoardMetrics = parse_board(arts.board)
        except (OSError, ValueError) as e:
            return GateResult.fail(
                self.name,
                [Diagnostic(gate=self.name, code="board_unreadable", message=f"could not read {arts.board}: {e}")],
            )
        diags: list[Diagnostic] = []
        if not m.has_outline:
            diags.append(
                Diagnostic(
                    gate=self.name,
                    code="no_outline",
                    message="the board has no closed Edge.Cuts outline; it cannot be manufactured",
                )
            )
        if m.copper_layers != spec.board.layers:
            diags.append(
                Diagnostic(
                    gate=self.name,
                    code="layer_mismatch",
                    message=f"board has {m.copper_layers} copper layers but the spec requires {spec.board.layers}",
                )
            )
        if spec.board.max_size_mm is not None:
            max_w, max_h = spec.board.max_size_mm
            if m.width_mm > max_w + 0.01 or m.height_mm > max_h + 0.01:
                diags.append(
                    Diagnostic(
                        gate=self.name,
                        code="too_large",
                        message=(
                            f"board is {m.width_mm:.2f} x {m.height_mm:.2f} mm but the spec limits it to "
                            f"{max_w:g} x {max_h:g} mm"
                        ),
                    )
                )
        if m.thickness_mm and abs(m.thickness_mm - spec.board.thickness_mm) > 0.2:
            diags.append(
                Diagnostic(
                    gate=self.name,
                    code="thickness_mismatch",
                    message=f"board thickness is {m.thickness_mm:g} mm; the spec requires {spec.board.thickness_mm:g} mm",
                )
            )
        metrics = {**m.as_dict(), "footprints": float(m.footprints)}
        if diags:
            return GateResult.fail(self.name, diags, metrics=metrics, failed_items=len(diags))
        return GateResult.ok(
            self.name,
            metrics=metrics,
            claims=[
                f"board outline {m.width_mm:.1f} x {m.height_mm:.1f} mm, {m.copper_layers} copper layer(s), "
                f"{m.thickness_mm:g} mm thick, {m.footprints} footprint(s)"
            ],
        )
