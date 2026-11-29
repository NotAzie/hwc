"""KiCad artifact readers: board geometry, DRC/ERC reports, custom design rules.

Everything here is read-only except `write_custom_rules`, which materializes the
spec's manufacturing limits as a KiCad `.kicad_dru` next to the board so `kicad-cli
pcb drc` actually enforces them.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .netlist import Netlist, NetlistFormatError, Node, ObservedNet, norm_component, norm_pin
from .sexpr import as_float, child, children, parse_sexpr, tag, walk
from .spec import Board


@dataclass
class BoardMetrics:
    width_mm: float = 0.0
    height_mm: float = 0.0
    area_mm2: float = 0.0
    copper_layers: int = 0
    thickness_mm: float = 0.0
    footprints: int = 0
    has_outline: bool = False

    def as_dict(self) -> dict[str, float]:
        return {
            "board_width_mm": round(self.width_mm, 3),
            "board_height_mm": round(self.height_mm, 3),
            "board_area_mm2": round(self.area_mm2, 3),
            "copper_layers": float(self.copper_layers),
            "board_thickness_mm": self.thickness_mm,
        }


_OUTLINE_LAYER = "Edge.Cuts"
_OUTLINE_PRIMS = frozenset({"gr_rect", "gr_line", "gr_poly", "gr_arc", "gr_circle", "gr_curve"})
_POINT_TAGS = frozenset({"start", "end", "mid", "xy", "center", "at"})


def _collect_points(node: Any, out: list[tuple[float, float]]) -> None:
    if isinstance(node, list):
        for candidate in node:
            if isinstance(candidate, list):
                if tag(candidate) in _POINT_TAGS and len(candidate) >= 3:
                    x, y = as_float(candidate[1]), as_float(candidate[2])
                    if x is not None and y is not None:
                        out.append((x, y))
                _collect_points(candidate, out)


def _footprint_ref(footprint: list[Any]) -> str | None:
    for node in footprint[1:]:
        if not isinstance(node, list):
            continue
        if tag(node) == "property" and len(node) >= 3 and str(node[1]) == "Reference":
            return str(node[2])
        if tag(node) == "fp_text" and len(node) >= 3 and str(node[1]) == "reference":
            return str(node[2])
    return None


def parse_board_netlist(path: Path) -> Netlist:
    """Extract compiled connectivity from a KiCad board's footprint pads.

    This is the authoritative connectivity a real atopile build produces (atopile
    applies its netlist to the layout; it does not emit a separate .net by default).
    Footprints identify parts by *designator* (R1), so specs should declare `reference`.
    """
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    try:
        tree = parse_sexpr(text)
    except ValueError as e:
        raise NetlistFormatError(f"board S-expression is invalid: {e}") from e
    nets: dict[str, list[Node]] = {}
    components: dict[str, set[str]] = {}
    for fp in [*walk(tree, "footprint"), *walk(tree, "module")]:
        ref = _footprint_ref(fp)
        if not ref or ref.endswith("?"):
            continue
        comp = norm_component(ref)
        components.setdefault(comp, set())
        for pad in children(fp, "pad"):
            if len(pad) < 2:
                continue
            pad_name = str(pad[1])
            components[comp].add(norm_pin(pad_name))
            net_node = child(pad, "net")
            if not net_node or len(net_node) < 2:
                continue  # unconnected pad
            name = str(net_node[2]) if len(net_node) >= 3 else f"net_{net_node[1]}"
            nets.setdefault(name, []).append(Node(ref, pad_name))
    if not nets:
        raise NetlistFormatError(
            f"no pad-to-net connections found in {Path(path).name}; the board has no applied netlist "
            "(was the build's netlist step run?)"
        )
    return Netlist(
        nets=[ObservedNet(name, nodes) for name, nodes in nets.items()],
        components=components,
        source=str(path),
    )


def _outline_points(nodes: Any, out: list[tuple[float, float]]) -> None:
    """Collect every point belonging to an Edge.Cuts primitive, at any nesting depth."""
    if not isinstance(nodes, list):
        return
    for node in nodes:
        if not isinstance(node, list):
            continue
        if tag(node) in _OUTLINE_PRIMS:
            layer = child(node, "layer")
            if layer and len(layer) > 1 and str(layer[1]) == _OUTLINE_LAYER:
                _collect_points(node, out)
        _outline_points(node, out)


def parse_board(path: Path) -> BoardMetrics:
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    tree = parse_sexpr(text)
    m = BoardMetrics()

    gen = next(iter(walk(tree, "general")), None)
    if gen:
        th = child(gen, "thickness")
        if th and len(th) > 1:
            m.thickness_mm = as_float(th[1]) or 0.0

    layers = next(iter(walk(tree, "layers")), None)
    if layers:
        names = [str(c[1]) for c in layers[1:] if isinstance(c, list) and len(c) > 1]
        m.copper_layers = sum(1 for n in names if n.endswith(".Cu"))
    if not m.copper_layers:  # fallback for boards that only list stackup names
        m.copper_layers = len(set(re.findall(r'"([^"]*\.Cu)"', text)))

    m.footprints = sum(1 for _ in walk(tree, "footprint")) + sum(1 for _ in walk(tree, "module"))

    pts: list[tuple[float, float]] = []
    _outline_points(tree, pts)
    if pts:
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        m.width_mm = max(xs) - min(xs)
        m.height_mm = max(ys) - min(ys)
        m.has_outline = m.width_mm > 0 and m.height_mm > 0
        m.area_mm2 = m.width_mm * m.height_mm
    return m


# --------------------------------------------------------------------------- reports
@dataclass
class Violation:
    type: str
    severity: str
    description: str
    items: list[str] = field(default_factory=list)

    def render(self) -> str:
        where = f" [{'; '.join(self.items[:2])}]" if self.items else ""
        return f"{self.type}: {self.description}{where}"


_REPORT_GROUPS = ("violations", "unconnected_items", "schematic_parity", "issues", "errors")


def parse_kicad_report(text: str) -> list[Violation]:
    """Parse a `kicad-cli ... --format json` ERC/DRC report (KiCad 8/9/10 shapes)."""
    try:
        data: Any = json.loads(text)
    except ValueError as e:
        raise ValueError(f"report is not valid JSON: {e}") from e
    if not isinstance(data, dict):
        raise ValueError("report JSON must be an object")
    out: list[Violation] = []
    for key in _REPORT_GROUPS:
        group = data.get(key)
        if not isinstance(group, list):
            continue
        for entry in group:
            if not isinstance(entry, dict):
                continue
            vtype = str(entry.get("type") or key)
            severity = str(entry.get("severity") or "").lower()
            if not severity:
                severity = "error" if key in ("violations", "unconnected_items", "errors") else "warning"
            desc = str(entry.get("description") or entry.get("message") or vtype).strip()
            items: list[str] = []
            for item in entry.get("items") or []:
                if isinstance(item, dict):
                    txt = str(item.get("description") or item.get("text") or "").strip()
                    if txt:
                        items.append(txt)
                elif isinstance(item, str):
                    items.append(item)
            out.append(Violation(vtype, severity, desc, items))
    return out


def count_by_severity(violations: list[Violation]) -> tuple[list[Violation], list[Violation]]:
    errors = [v for v in violations if v.severity == "error"]
    warnings = [v for v in violations if v.severity != "error"]
    return errors, warnings


# --------------------------------------------------------------------------- custom rules
def write_custom_rules(board_path: Path, board: Board) -> Path:
    """Write `<board>.kicad_dru` so DRC enforces the spec's limits, not just KiCad defaults."""
    rules = [
        "(version 1)",
        '; Generated by hwc from the spec. Do not edit by hand: regenerate the design instead.',
        f'(rule "hwc_min_track_width" (constraint track_width (min {board.min_trace_mm:.3f}mm)))',
        f'(rule "hwc_min_clearance" (constraint clearance (min {board.min_clearance_mm:.3f}mm)))',
        f'(rule "hwc_min_hole" (constraint hole_size (min {board.min_drill_mm:.3f}mm)))',
    ]
    path = Path(board_path).with_suffix(".kicad_dru")
    path.write_text("\n".join(rules) + "\n", encoding="utf-8")
    return path
