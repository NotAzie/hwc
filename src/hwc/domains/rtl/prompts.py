from __future__ import annotations

from .spec import RTLSpec

SYSTEM_RTL = """\
You are a senior digital design engineer who writes synthesizable Verilog.
Hard rules:
1. One file, containing a module with the EXACT name, port names, directions and widths from the specification. Helper modules in the same file are allowed.
2. Fully synthesizable: no `initial` blocks, no delays (#), no $display/$finish, no force/release, no tri-state, no real numbers, no testbench code.
3. Combinational logic: `assign` or `always @*` with blocking assignments. Assign every output on every path (defaults first, `default:` in every case). Latches are rejected.
4. Sequential logic: `always @(posedge clk)` (or with the async reset edge if specified) using non-blocking assignments only. Implement reset exactly as specified.
5. Implement the GENERAL behavior. Never special-case example values: hidden randomized vectors compare your design against a golden model, and the synthesized netlist is simulated too.
6. When asked to optimize area, share logic, avoid unnecessary registers and wide intermediates.
Plain Verilog-2005 is preferred (SystemVerilog `logic`, `always_ff`, `always_comb` are accepted)."""

TIMING_CONTRACT = (
    "Timing contract (used by the hidden tests): inputs change just after a rising clock edge; outputs "
    "are sampled just BEFORE the next rising edge. A registered output therefore shows the state "
    "produced by all PREVIOUS edges; a combinational path shows the CURRENT inputs."
)


def module_header(spec: RTLSpec) -> str:
    itf = spec.interface
    params = ""
    if itf.parameters:
        params = " #(" + ", ".join(f"parameter {k} = {v}" for k, v in itf.parameters.items()) + ")"
    lines: list[str] = []
    if itf.clock:
        lines.append(f"    input  wire {itf.clock.name}")
    if itf.reset:
        lines.append(f"    input  wire {itf.reset.name}")
    for p in itf.ports:
        rng = f"[{p.width - 1}:0] " if p.width > 1 else ""
        kind = "input  wire" if p.direction.value == "input" else "output wire"
        lines.append(f"    {kind} {rng}{p.name}")
    return f"module {spec.name}{params} (\n" + ",\n".join(lines) + "\n);"


def render_spec(spec: RTLSpec) -> str:
    itf, beh, con = spec.interface, spec.behavior, spec.constraints
    out = [f"SPECIFICATION: module `{spec.name}`"]
    if spec.description:
        out.append(f"Description: {spec.description.strip()}")
    out.append(f"Kind: {beh.kind}")
    if itf.clock:
        out.append(f"Clock: `{itf.clock.name}` (rising edge, {itf.clock.period_ns:g} ns period)")
    if itf.reset:
        r = itf.reset
        out.append(
            f"Reset: `{r.name}` active-{'low' if r.active_low else 'high'}, "
            f"{'synchronous' if r.synchronous else 'asynchronous'}. {beh.reset_behavior}".rstrip()
        )
    out.append("Required interface (you may change `output wire` to `output reg`; keep everything else):")
    out.append("```verilog\n" + module_header(spec) + "\n```")
    out.append("Port notes:")
    for p in itf.ports:
        out.append(f"  - {p.name} ({p.direction.value}, {p.width} bit{'s' if p.width > 1 else ''}): {p.description}".rstrip(": "))
    out.append(f"Behavior summary: {beh.summary.strip()}")
    out.append("Rules:")
    out += [f"  {i}. {r}" for i, r in enumerate(beh.rules, 1)]
    cons = []
    if con.max_cells:
        cons.append(f"at most {con.max_cells} cells after Yosys generic synthesis")
    if con.max_flops is not None:
        cons.append(f"at most {con.max_flops} flip-flops")
    if con.max_logic_depth:
        cons.append(f"logic depth <= {con.max_logic_depth}")
    if con.target_clock_mhz:
        cons.append(f"target clock {con.target_clock_mhz:g} MHz (keep logic shallow)")
    if con.forbid_latches:
        cons.append("no latches")
    if cons:
        out.append("Hard constraints: " + "; ".join(cons) + ".")
    if beh.kind == "sequential":
        out.append(TIMING_CONTRACT)
    return "\n".join(out)


def golden_system(spec: RTLSpec) -> str:
    itf = spec.interface
    rst = ""
    if itf.reset:
        lvl = 0 if itf.reset.active_low else 1
        rst = (
            f" The reset input `{itf.reset.name}` is passed in `inputs` as a RAW LEVEL; it is asserted when it equals {lvl}. "
            + (
                "Reset is SYNCHRONOUS: in a cycle where it is asserted, the outputs you return still reflect the state BEFORE the edge; "
                "the state becomes the reset state after this call."
                if itf.reset.synchronous
                else "Reset is ASYNCHRONOUS: in a cycle where it is asserted, clear the state FIRST, then compute outputs from the cleared state."
            )
        )
    return (
        "You write cycle-accurate Python REFERENCE MODELS of hardware from a specification. You have never seen "
        "any implementation; the model is the source of truth that an RTL design will be tested against.\n"
        "Define exactly this in one ```python block:\n"
        "    class Model:\n"
        "        def __init__(self, params): ...   # params: dict of module parameters\n"
        "        def reset(self): ...              # power-up/reset state\n"
        "        def step(self, inputs): ...       # inputs: dict port_name -> int; returns dict output_name -> int\n"
        "`step` is called once per clock cycle (once per evaluation for combinational designs). It returns the outputs as "
        "observed during that cycle BEFORE the next rising edge (so combinational paths from the current inputs are included "
        "and registered outputs show state from earlier edges), and then advances the internal state as the edge would."
        + rst
        + "\nReturn a value for EVERY output (None means don't-care). Values are truncated to the port width by the harness. "
        "Use only plain Python (no imports except `math`, no I/O, no randomness). Be exact about edge cases (overflow wrap, "
        "signedness as specified, flags)."
    )


def golden_user(spec: RTLSpec) -> str:
    return render_spec(spec) + "\n\nWrite the Python reference model now (one ```python block, nothing else)."


_NL_CHEATSHEET = """\
You convert hardware requirements into a STRICT YAML spec for an RTL (Verilog) compiler.
Rules:
- Output ONE ```yaml block. Unknown keys are rejected.
- `interface.ports` lists only data ports. The clock and reset are declared via `interface.clock` / `interface.reset` and must NOT appear in ports.
- Sequential designs need both clock and reset; combinational designs must have neither.
- Port fields: name, direction (input|output), width (int), description.
- behavior: kind (combinational|sequential), summary, rules (numbered, testable statements), reset_behavior.
- verification.directed (optional but valuable): author-provided tests. Each step has `inputs` (raw levels; unmentioned inputs keep their value, reset defaults to deasserted) and `expect` (outputs sampled BEFORE the next clock edge). Only include expected values you are certain about.
- optimization.objectives (optional): metric in {cells, flops, logic_depth}, direction minimize|maximize, optional target.
- constraints (optional): max_cells, max_flops, max_logic_depth, target_clock_mhz.
Example:
"""

EXAMPLE_SPEC_YAML = """\
schema_version: "1"
name: counter4
domain: rtl
description: 4-bit up counter with enable and synchronous active-low reset.
interface:
  clock: {name: clk, period_ns: 10}
  reset: {name: rst_n, active_low: true, synchronous: true}
  ports:
    - {name: en, direction: input, width: 1, description: count enable}
    - {name: count, direction: output, width: 4, description: current count}
behavior:
  kind: sequential
  summary: Counts up by one on each clock edge when en is 1, wrapping from 15 to 0.
  rules:
    - When rst_n is low at a clock edge, count becomes 0.
    - Otherwise, when en is 1 at a clock edge, count increments by 1 modulo 16.
    - Otherwise count holds its value.
  reset_behavior: count is 0 after reset.
verification:
  directed:
    - name: count_up
      steps:
        - {inputs: {en: 1}, expect: {count: 0}}
        - {inputs: {en: 1}, expect: {count: 1}}
        - {inputs: {en: 1}, expect: {count: 2}}
        - {inputs: {en: 0}, expect: {count: 3}}
        - {inputs: {en: 0}, expect: {count: 3}}
optimization:
  objectives:
    - {metric: cells, direction: minimize}
"""


def authoring_guide() -> str:
    return _NL_CHEATSHEET + EXAMPLE_SPEC_YAML