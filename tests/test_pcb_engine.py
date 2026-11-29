"""PCB domain end-to-end with a fake atopile + kicad-cli toolchain (no EDA tools needed)."""

import json
from pathlib import Path

from hwc.config import BudgetConfig, HWCConfig
from hwc.core.loop import Engine
from hwc.core.registry import get_plugin
from hwc.core.toolchain import FakeRunner, ProcResult
from hwc.core.types import RunStatus, StopReason
from hwc.domains.pcb.prompts import EXAMPLE_SPEC_YAML
from hwc.llm.scripted import ScriptedLLM
from hwc.spec.loader import parse_spec_text

DESIGN = """```ato
import Resistor

module divider:
    signal vin
    signal vmid
    signal gnd

    r1 = new Resistor
    r2 = new Resistor

    r1.unnamed[0] ~ vin
    r1.unnamed[1] ~ vmid
    r2.unnamed[0] ~ vmid
    r2.unnamed[1] ~ gnd
```"""

BOARD = """(kicad_pcb (version 20240108) (generator "pcbnew")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (gr_rect (start 0 0) (end 20 10) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))
  (footprint "R_0402" (layer "F.Cu") (at 5 5))
  (footprint "R_0402" (layer "F.Cu") (at 10 5))
)"""

# What a real atopile build produces: connectivity lives in footprint pads, and parts
# are identified by designator (matching the spec's `reference`).
BOARD_WITH_NETS = """(kicad_pcb (version 20240108) (generator "pcbnew")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal))
  (gr_rect (start 0 0) (end 20 10) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))
  (footprint "R_0402" (layer "F.Cu") (at 5 5)
    (property "Reference" "R1" (at 0 0 0) (layer "F.SilkS"))
    (pad "1" smd roundrect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 1 "vin"))
    (pad "2" smd roundrect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "vmid")))
  (footprint "R_0402" (layer "F.Cu") (at 10 5)
    (property "Reference" "R2" (at 0 0 0) (layer "F.SilkS"))
    (pad "1" smd roundrect (at -0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 2 "vmid"))
    (pad "2" smd roundrect (at 0.5 0) (size 0.5 0.5) (layers "F.Cu") (net 3 "gnd")))
)"""


def good_netlist() -> dict:
    return {
        "components": [{"ref": "r1", "pins": ["p1", "p2"]}, {"ref": "r2", "pins": ["p1", "p2"]}],
        "nets": [
            {"name": "vin", "nodes": [{"ref": "r1", "pin": "p1"}]},
            {"name": "vmid", "nodes": [{"ref": "r1", "pin": "p2"}, {"ref": "r2", "pin": "p1"}]},
            {"name": "gnd", "nodes": [{"ref": "r2", "pin": "p2"}]},
        ],
    }


def shorted_netlist() -> dict:
    return {
        "nets": [
            {"name": "vin", "nodes": [{"ref": "r1", "pin": "p1"}]},
            {"name": "vmid", "nodes": [
                {"ref": "r1", "pin": "p2"}, {"ref": "r2", "pin": "p1"}, {"ref": "r2", "pin": "p2"},
            ]},
        ]
    }


def violation(kind: str, severity: str = "error") -> dict:
    return {"violations": [{"type": kind, "severity": severity, "description": f"{kind} problem", "items": [{"description": "item"}]}]}


def fake_runner(*, netlist: dict | None = None, board: str | None = BOARD, schematic: bool = False,
                drc_report: dict | None = None, erc_report: dict | None = None) -> FakeRunner:
    def ato(argv, cwd):
        if "--version" in argv:
            return ProcResult(list(argv), 0, "ato 0.16.15", "", 0.0)
        (cwd / "build" / "default").mkdir(parents=True, exist_ok=True)
        (cwd / "layout" / "default").mkdir(parents=True, exist_ok=True)
        if netlist is not None:
            (cwd / "build" / "default" / "netlist.json").write_text(json.dumps(netlist))
        (cwd / "build" / "default" / "bom.csv").write_text("ref,value\nr1,10k\n")
        if board is not None:
            (cwd / "layout" / "default" / "default.kicad_pcb").write_text(board)
        if schematic:
            (cwd / "layout" / "default" / "default.kicad_sch").write_text("(kicad_sch)")
        return ProcResult(list(argv), 0, "INFO Build successful!", "", 0.0)

    def kicad(argv, cwd):
        if "--version" in argv:
            return ProcResult(list(argv), 0, "kicad-cli 9.0", "", 0.0)
        out = Path(argv[argv.index("--output") + 1])
        report = (drc_report if "drc" in argv else erc_report) or {"violations": []}
        out.write_text(json.dumps(report))
        return ProcResult(list(argv), 5 if report.get("violations") else 0, "", "", 0.0)

    return FakeRunner({"ato": ato, "kicad-cli": kicad})


def make_spec(**verification) -> object:
    spec = parse_spec_text(EXAMPLE_SPEC_YAML)
    spec.optimization.objectives.clear()
    spec.optimization.max_iterations = 0
    for key, value in verification.items():
        setattr(spec.verification, key, value)
    return spec


def run(tmp_path, runner, spec, responses=(DESIGN,), config=None):
    llm = ScriptedLLM(list(responses))
    engine = Engine(get_plugin("pcb"), llm, config or HWCConfig(), tmp_path / "run", runner=runner)
    return engine.run(spec)


FAIL_CFG = HWCConfig(budget=BudgetConfig(max_iterations=1, plateau_patience=5))


def test_connectivity_from_board_pads_without_a_netlist(tmp_path):
    res = run(tmp_path, fake_runner(netlist=None, board=BOARD_WITH_NETS), make_spec())
    assert res.status == RunStatus.VERIFIED, res.message
    assert "extracted connectivity from board pads" in res.confidence


def test_pcb_end_to_end_verified(tmp_path):
    res = run(tmp_path, fake_runner(netlist=good_netlist()), make_spec())
    assert res.status == RunStatus.VERIFIED, res.message
    assert res.metrics["board_area_mm2"] == 200.0
    assert res.metrics["copper_layers"] == 2.0
    assert res.metrics["drc_violations"] == 0.0
    assert "KiCad PCB DRC: 0 errors" in res.confidence
    assert "atopile emits no KiCad schematic" in res.confidence
    kinds = {a.kind for a in res.artifacts}
    assert {"pcb", "netlist", "bom", "pcb-source"} <= kinds
    assert any(a.path == "reports/drc.json" for a in res.artifacts)


def test_shorted_nets_fail_connectivity(tmp_path):
    res = run(tmp_path, fake_runner(netlist=shorted_netlist()), make_spec(), config=FAIL_CFG)
    assert res.status == RunStatus.FAILED
    assert "shorted" in res.message, res.message


def test_drc_violation_is_a_hard_failure(tmp_path):
    res = run(tmp_path, fake_runner(netlist=good_netlist(), drc_report=violation("clearance")), make_spec(), config=FAIL_CFG)
    assert res.status == RunStatus.FAILED
    assert "failed at gate 'drc'" in res.message and "clearance" in res.message


def test_kicad_erc_violation_is_a_hard_failure(tmp_path):
    res = run(
        tmp_path,
        fake_runner(netlist=good_netlist(), schematic=True, erc_report=violation("power_pin_not_driven")),
        make_spec(),
        config=FAIL_CFG,
    )
    assert res.status == RunStatus.FAILED
    assert "failed at gate 'erc'" in res.message and "power_pin_not_driven" in res.message


def test_layout_missing_fails_by_default(tmp_path):
    res = run(tmp_path, fake_runner(netlist=good_netlist(), board=None), make_spec(), config=FAIL_CFG)
    assert res.status == RunStatus.FAILED
    assert "no .kicad_pcb layout" in res.message


def test_part_picking_signin_is_an_environment_abort(tmp_path):
    def ato(argv, cwd):
        if "--version" in argv:
            return ProcResult(list(argv), 0, "ato 0.15.9", "", 0.0)
        return ProcResult(
            list(argv), 1,
            "Sign-in required\nPart picking on atopile 0.15.8 requires sign-in. Run `ato auth login`",
            "", 0.0,
        )

    res = run(tmp_path, FakeRunner({"ato": ato}), make_spec(), config=FAIL_CFG)
    assert res.status == RunStatus.ABORTED
    assert res.stop_reason == StopReason.ENVIRONMENT
    assert "ato auth login" in res.message


def test_layout_optional_verifies_netlist_only(tmp_path):
    res = run(tmp_path, fake_runner(netlist=good_netlist(), board=None), make_spec(require_layout=False))
    assert res.status == RunStatus.VERIFIED, res.message
    assert "DRC not run" in res.confidence
