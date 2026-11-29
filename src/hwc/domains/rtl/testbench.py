"""Deterministic, harness-generated Verilog testbench driven by a stimulus file.

Per stimulus line: <data inputs...> [reset] <check> then per output: <expected> <care-mask>  (all hex).
Clocked: inputs applied at negedge, outputs sampled at 80% of the way to the next posedge.
"""

from __future__ import annotations

from .spec import RTLSpec


def render_testbench(
    spec: RTLSpec, *, stim_file: str, n_cycles: int, with_params: bool, max_report: int = 8
) -> str:
    itf = spec.interface
    ins, outs = spec.inputs, spec.outputs
    clk, rst = itf.clock, itf.reset
    period = clk.period_ns if clk else 10.0
    half = period / 2.0

    def rng(w: int) -> str:
        return f"[{w - 1}:0] " if w > 1 else ""

    L: list[str] = ["`timescale 1ns/1ps", "module hwc_tb;"]
    for p in ins:
        L.append(f"  reg {rng(p.width)}{p.name};")
    if rst:
        L.append(f"  reg {rst.name};")
    if clk:
        L.append(f"  reg {clk.name};")
    for p in outs:
        L.append(f"  wire {rng(p.width)}{p.name};")
        L.append(f"  reg {rng(p.width)}hwc_exp_{p.name};")
        L.append(f"  reg {rng(p.width)}hwc_msk_{p.name};")
    L += [
        "  reg hwc_chk, hwc_done, hwc_bad;",
        "  integer hwc_fd, hwc_rc, hwc_cyc, hwc_nchk, hwc_nfail, hwc_nprint;",
        f"  localparam real HWC_HALF = {half:.6f};",
    ]
    conns = [f".{p.name}({p.name})" for p in itf.ports]
    if clk:
        conns.append(f".{clk.name}({clk.name})")
    if rst:
        conns.append(f".{rst.name}({rst.name})")
    params = ", ".join(f".{k}({v})" for k, v in itf.parameters.items())
    pfx = f"#({params}) " if (params and with_params) else ""
    L.append(f"  {spec.name} {pfx}hwc_dut ({', '.join(conns)});")
    if clk:
        L.append(f"  always #(HWC_HALF) {clk.name} = ~{clk.name};")

    targets = [p.name for p in ins] + ([rst.name] if rst else []) + ["hwc_chk"]
    for p in outs:
        targets += [f"hwc_exp_{p.name}", f"hwc_msk_{p.name}"]
    fmt = " ".join(["%h"] * len(targets))

    L.append("  initial begin")
    for p in ins:
        L.append(f"    {p.name} = 0;")
    if rst:
        L.append(f"    {rst.name} = {spec.reset_asserted};")
    if clk:
        L.append(f"    {clk.name} = 0;")
    L += [
        "    hwc_nchk = 0; hwc_nfail = 0; hwc_nprint = 0; hwc_cyc = 0; hwc_done = 0;",
        f'    hwc_fd = $fopen("{stim_file}", "r");',
        '    if (hwc_fd == 0) begin $display("HWC_FATAL cannot open stimulus file"); $finish; end',
        "    while (!hwc_done) begin",
    ]
    if clk:
        L.append(f"      @(negedge {clk.name});")
    L.append(f'      hwc_rc = $fscanf(hwc_fd, "{fmt}", {", ".join(targets)});')
    L.append(f"      if (hwc_rc != {len(targets)}) hwc_done = 1;")
    L.append("      else begin")
    L.append("        #(HWC_HALF*0.8);" if clk else "        #(HWC_HALF);")
    L.append("        hwc_bad = 0;")
    L.append("        if (hwc_chk) begin")
    L.append("          hwc_nchk = hwc_nchk + 1;")
    for p in outs:
        L += [
            f"          if ((({p.name} ^ hwc_exp_{p.name}) & hwc_msk_{p.name}) !== 0) begin",
            "            hwc_bad = 1;",
            f"            if (hwc_nprint < {max_report}) begin",
            "              hwc_nprint = hwc_nprint + 1;",
            f'              $display("HWC_MISMATCH cycle=%0d port=%s got=%h exp=%h mask=%h", hwc_cyc, "{p.name}", {p.name}, hwc_exp_{p.name}, hwc_msk_{p.name});',
            "            end",
            "          end",
        ]
    L.append("          if (hwc_bad) hwc_nfail = hwc_nfail + 1;")
    L.append("        end")
    L.append("        hwc_cyc = hwc_cyc + 1;")
    if not clk:
        L.append("        #(HWC_HALF);")
    L += [
        "      end",
        "    end",
        '    $display("HWC_RESULT checked=%0d failed=%0d cycles=%0d", hwc_nchk, hwc_nfail, hwc_cyc);',
        "    $finish;",
        "  end",
        f'  initial begin #({(n_cycles + 50) * period * 2.0:.1f}); $display("HWC_TIMEOUT"); $finish; end',
        "endmodule",
    ]
    return "\n".join(L) + "\n"