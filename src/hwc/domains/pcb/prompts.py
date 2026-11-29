from __future__ import annotations

import re

from .spec import VALUE_INTERVAL_TOKENS, PCBSpec

# atopile's standard-library two-terminal parts expose `unnamed[0..]`, not `p1`/`p2`.
# (Verified against atopile 0.14.1010 and 0.15.9: Resistor.unnamed is a 2-element list.)
_TWO_TERMINAL = frozenset({"Resistor", "Capacitor", "Inductor"})
_PARAMETER = {"Resistor": "resistance", "Capacitor": "capacitance", "Inductor": "inductance"}


def parameter_value(value: str, tolerance: str = "") -> str:
    """Render a component parameter, using the spec's tolerance for exact values."""
    v = value.strip()
    if any(token in v for token in VALUE_INTERVAL_TOKENS):
        return v
    t = re.sub(r"^(?:\+/-|±|~)\s*", "", tolerance.strip())
    return f"{v} +/- {t}" if t else v


def pin_ref(part: str, pin: str) -> str:
    """Map a spec pin to the reference the design must use in .ato."""
    if part in _TWO_TERMINAL:
        m = re.fullmatch(r"(?:p|pin)?\s*(\d+)", pin.strip().lower())
        if m:
            return f"unnamed[{int(m.group(1)) - 1}]"
    return pin

SYSTEM_PCB = """\
You are a senior electronics engineer who writes atopile (.ato) source for real circuit boards.
Hard rules:
1. One file (`main.ato`) containing exactly one module named after the design. Do NOT write ato.yaml.
2. Instantiate every component from the spec with the EXACT instance name:
       r1 = new Resistor
   The instance name is the connectivity contract; renaming it fails verification.
3. Import only the component classes the spec names (`import Resistor`). No registry packages, no
   network access, no external files.
4. Declare every net in the spec as a module-level `signal <name>`, then connect every pin exactly
   once: `r1.unnamed[0] ~ vin`, `r2.unnamed[1] ~ gnd`. Never invent, merge, rename or omit a net.
   Two-terminal standard-library parts (Resistor/Capacitor/Inductor) expose pins as `unnamed[0]`,
   `unnamed[1]`, ... — NOT `p1`/`p2`. Named pins on other parts are used as-is.
5. Do not add components, nets or pins that the spec does not declare.
6. Keep it minimal: no decorative circuitry, no test logic, no comments that change the build.
The design is compiled with atopile and checked against a deterministic connectivity oracle; the
board is then manufactured-rule-checked with KiCad DRC."""


def render_spec(spec: PCBSpec) -> str:
    b = spec.board
    out = [f"PCB SPECIFICATION: module `{spec.name}`"]
    if spec.description:
        out.append(f"Description: {spec.description.strip()}")
    out.append(f"Board: {b.layers} copper layer(s), {b.thickness_mm:g} mm thick")
    size = f"; max size {b.max_size_mm[0]:g} x {b.max_size_mm[1]:g} mm" if b.max_size_mm else ""
    out.append(
        f"Manufacturing limits: min trace {b.min_trace_mm:g} mm, min clearance {b.min_clearance_mm:g} mm, "
        f"min drill {b.min_drill_mm:g} mm{size}"
    )
    out.append("Components (instance = new Class; pins):")
    for c in spec.components:
        extra = []
        if c.reference:
            extra.append(f"ref {c.reference}")
        if c.value:
            extra.append(f"value {c.value}" + (f", tolerance {c.tolerance}" if c.tolerance else ""))
        suffix = f" ({', '.join(extra)})" if extra else ""
        out.append(f"  - {c.instance} = new {c.part}; pins {', '.join(c.pins)}{suffix}")
    out.append(
        "Nets (every listed pin must end up on exactly this net). The .ato reference to use "
        "is shown in parentheses when it differs from the spec pin name):"
    )
    by_inst = {c.instance: c for c in spec.components}
    for n in spec.nets:
        kind = n.kind + (f", {n.voltage:g} V" if n.kind in ("power", "ground") else "")
        rendered = []
        for m in n.members:
            ref = pin_ref(by_inst[m.component].part, m.pin)
            rendered.append(f"{m.component}.{ref}" + (f" (spec pin {m.pin})" if ref != m.pin else ""))
        out.append(f"  - net `{n.name}` ({kind}) connects: " + ", ".join(rendered))
    v = spec.verification
    checks = [
        "atopile build",
        "connectivity oracle",
        "ERC" if v.require_erc else "ERC disabled",
        "KiCad DRC" if v.require_drc else "DRC disabled",
        "layout required" if v.require_layout else "layout optional",
    ]
    out.append("Verification: " + "; ".join(checks) + ".")
    out.append("")
    out.append(
        "Required file shape (atopile uses ':' and indentation — never braces or semicolons). "
        "Use these names and this structure:"
    )
    imports = sorted({c.part for c in spec.components})
    for part in imports:
        out.append(f"    import {part}")
    out.append("")
    out.append(f"    module {spec.name}:")
    for n in spec.nets:
        out.append(f"        signal {n.name}")
    out.append("")
    for c in spec.components:
        out.append(f"        {c.instance} = new {c.part}")
        if c.value and c.part in _PARAMETER:
            out.append(
                f"        {c.instance}.{_PARAMETER[c.part]} = {parameter_value(c.value, c.tolerance)}"
            )
    out.append("")
    for n in spec.nets:
        for m in n.members:
            out.append(f"        {m.component}.{pin_ref(by_inst[m.component].part, m.pin)} ~ {n.name}")
    return "\n".join(out)


_NL_CHEATSHEET = """\
You convert PCB requirements into a STRICT YAML spec for an atopile/KiCad compiler.
Rules:
- Output ONE ```yaml block. Unknown keys are rejected.
- `components`: instance (the .ato variable name), part (an importable atopile class such as
  Resistor/Capacitor), optional reference/value, and `pins` (the pin names that class exposes).
  `tolerance` (e.g. 1%) is required whenever `value` is an exact quantity; atopile picking rejects
  exact values. Writing the value as an interval (10kohm +/- 1%) also satisfies it.
- `nets`: a name, `members` as {component, pin}, and kind signal|power|ground. Power nets need
  voltage > 0; ground nets have voltage 0. A pin may belong to only one net.
- `board`: layers, thickness_mm, optional max_size_mm [w, h], min_trace_mm, min_clearance_mm, min_drill_mm.
- `verification`: require_layout (default true), require_erc, require_drc, exhaustive_pins, exhaustive_nets.
- `optimization.objectives` may use board_area_mm2, copper_layers, components, nets, pins_connected.
Example:
"""

EXAMPLE_SPEC_YAML = """\
schema_version: "1"
name: divider
domain: pcb
description: 10k/10k resistor divider module with a midpoint tap.
board:
  layers: 2
  thickness_mm: 1.6
  max_size_mm: [30, 20]
  min_trace_mm: 0.2
  min_clearance_mm: 0.2
  min_drill_mm: 0.3
components:
  - {instance: r1, part: Resistor, reference: R1, value: 10kohm, tolerance: 1%, pins: [p1, p2]}
  - {instance: r2, part: Resistor, reference: R2, value: 10kohm, tolerance: 1%, pins: [p1, p2]}
nets:
  - {name: vin, members: [{component: r1, pin: p1}], kind: power, voltage: 5.0}
  - {name: vmid, members: [{component: r1, pin: p2}, {component: r2, pin: p1}]}
  - {name: gnd, members: [{component: r2, pin: p2}], kind: ground}
optimization:
  objectives:
    - {metric: board_area_mm2, direction: minimize}
  max_iterations: 2
"""


def authoring_guide() -> str:
    return _NL_CHEATSHEET + EXAMPLE_SPEC_YAML
