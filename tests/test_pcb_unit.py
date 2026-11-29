import json

import pytest

from hwc.domains.pcb.kicad import parse_board, parse_board_netlist, parse_kicad_report, write_custom_rules
from hwc.domains.pcb.netlist import parse_netlist_text
from hwc.domains.pcb.prompts import EXAMPLE_SPEC_YAML, parameter_value, pin_ref, render_spec
from hwc.domains.pcb.spec import Board
from hwc.errors import SpecError
from hwc.spec.loader import parse_spec_text


def test_two_terminal_pins_map_to_unnamed():
    # Verified against atopile 0.14.1010/0.15.9: Resistor.unnamed is the pin list.
    assert pin_ref("Resistor", "p1") == "unnamed[0]"
    assert pin_ref("Resistor", "2") == "unnamed[1]"
    assert pin_ref("U1", "vcc") == "vcc"
    text = render_spec(parse_spec_text(EXAMPLE_SPEC_YAML))
    assert "r1.unnamed[0] (spec pin p1)" in text


def test_tolerance_comes_from_the_spec():
    # atopile 0.15 picking rejects exact values: "assigned to an exact value instead of an interval".
    assert parameter_value("10kohm", "1%") == "10kohm +/- 1%"
    assert parameter_value("10kohm", "±5%") == "10kohm +/- 5%"
    assert parameter_value("10kohm +/- 5%") == "10kohm +/- 5%"
    text = render_spec(parse_spec_text(EXAMPLE_SPEC_YAML))
    assert "r1.resistance = 10kohm +/- 1%" in text


def test_exact_value_requires_a_tolerance():
    missing = EXAMPLE_SPEC_YAML.replace(", tolerance: 1%", "")
    with pytest.raises(SpecError, match="tolerance"):
        parse_spec_text(missing)

BOARD = """(kicad_pcb (version 20240108) (generator "pcbnew")
  (general (thickness 1.6))
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (36 "B.SilkS" user))
  (gr_rect (start 0 0) (end 20 10) (stroke (width 0.1) (type solid)) (fill none) (layer "Edge.Cuts"))
  (footprint "R_0402" (layer "F.Cu") (at 5 5))
  (footprint "R_0402" (layer "F.Cu") (at 10 5))
)"""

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


@pytest.fixture
def spec():
    return parse_spec_text(EXAMPLE_SPEC_YAML)


def test_example_spec_valid(spec):
    assert spec.name == "divider" and spec.domain == "pcb"
    assert [(n.name, len(n.members)) for n in spec.nets] == [("vin", 1), ("vmid", 2), ("gnd", 1)]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda y: y.replace("{component: r1, pin: p2}", "{component: r1, pin: p9}"),  # unknown pin
        lambda y: y.replace("instance: r2", "instance: r1"),  # duplicate instance
        lambda y: y.replace("kind: ground}", "kind: ground, voltage: 5}"),  # ground must be 0 V
        lambda y: y.replace("voltage: 5.0}", "voltage: 0}"),  # power needs voltage
        lambda y: y.replace("name: vmid", "name: vin"),  # duplicate net
        lambda y: y.replace("{component: r2, pin: p1}", "{component: r2, pin: p1, bogus: 1}"),  # unknown key
    ],
)
def test_invalid_specs_rejected(mutate):
    with pytest.raises(SpecError):
        parse_spec_text(mutate(EXAMPLE_SPEC_YAML))


def test_netlist_json_list_and_dict_shapes():
    listed = {
        "nets": [
            {"name": "vmid", "nodes": [{"ref": "r1", "pin": "p2"}, {"ref": "divider.r2", "pin": "P1"}]},
            {"name": "gnd", "members": ["r2.p2"]},
        ]
    }
    nl = parse_netlist_text(json.dumps(listed))
    assert nl.nets[0].members == {("r1", "2"), ("r2", "1")}
    assert nl.nets[1].members == {("r2", "2")}

    mapped = {"nets": {"vin": [{"component": "r1", "pin": "p1"}], "gnd": ["r2.p2"]}}
    nl2 = parse_netlist_text(json.dumps(mapped))
    assert {n.name for n in nl2.nets} == {"vin", "gnd"}


def test_netlist_kicad_sexpr():
    text = """(netlist (nets
      (net (code "1") (name "vin") (node (ref "R1") (pin "1")))
      (net (code "2") (name "gnd") (node (ref "R2") (pin "2")))))"""
    nl = parse_netlist_text(text)
    assert nl.nets[0].members == {("r1", "1")}
    assert "r2" in nl.components


def test_netlist_rejects_unknown_format():
    with pytest.raises(ValueError, match="unrecognized netlist format"):
        parse_netlist_text("ref,value\nr1,10k\n")


def test_board_metrics(tmp_path):
    p = tmp_path / "default.kicad_pcb"
    p.write_text(BOARD)
    m = parse_board(p)
    assert m.has_outline and m.width_mm == 20 and m.height_mm == 10 and m.area_mm2 == 200
    assert m.copper_layers == 2 and m.thickness_mm == 1.6 and m.footprints == 2


def test_board_connectivity_from_pads(tmp_path):
    p = tmp_path / "default.kicad_pcb"
    p.write_text(BOARD_WITH_NETS)
    nl = parse_board_netlist(p)
    assert {n.name for n in nl.nets} == {"vin", "vmid", "gnd"}
    by_name = {n.name: n.members for n in nl.nets}
    assert by_name["vmid"] == {("r1", "2"), ("r2", "1")}
    assert nl.components["r1"] == {"1", "2"}


def test_custom_rules_materialize_spec_limits(tmp_path):
    board = tmp_path / "default.kicad_pcb"
    board.write_text(BOARD)
    rules = write_custom_rules(board, Board(layers=2, min_trace_mm=0.15, min_clearance_mm=0.18, min_drill_mm=0.25))
    assert rules.name == "default.kicad_dru"
    text = rules.read_text()
    assert "track_width (min 0.150mm)" in text
    assert "clearance (min 0.180mm)" in text
    assert "hole_size (min 0.250mm)" in text


def test_kicad_report_parsing():
    report = {
        "violations": [
            {"type": "clearance", "severity": "error", "description": "Clearance violation", "items": [{"description": "Track on F.Cu"}]}
        ],
        "unconnected_items": [{"type": "unconnected_items", "description": "Missing connection"}],
        "schematic_parity": [{"type": "extra_footprint", "severity": "warning", "description": "Footprint not in schematic"}],
    }
    violations = parse_kicad_report(json.dumps(report))
    assert len(violations) == 3
    assert violations[0].severity == "error" and violations[0].items == ["Track on F.Cu"]
    assert violations[1].severity == "error"  # defaults to error for unconnected items
    assert violations[2].severity == "warning"
