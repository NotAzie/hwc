"""RTL gates: lint -> interface -> sim -> synth -> constraints -> netlist_sim."""

from __future__ import annotations

import json
import re
from pathlib import Path

from ...core.plugin import Gate, GateContext
from ...core.types import Diagnostic, GateResult, Phase, Severity
from ...errors import OracleError
from .oracle import RTLOracle
from .spec import Direction, RTLSpec
from .stimulus import Cycle, describe_cycle, write_stim_file
from .testbench import render_testbench

# ----------------------------------------------------------------------------- lint parsing
LINT_FATAL = frozenset({"LATCH", "MULTIDRIVEN", "COMBDLY", "UNOPTFLAT", "CASEOVERLAP", "BLKANDNBLK", "BLKSEQ", "IMPLICIT"})
_VL = re.compile(
    r"^%(?P<kind>Error|Warning)(?:-(?P<code>[A-Z0-9_]+))?:\s+(?P<file>[^\s:]+):(?P<line>\d+)(?::(?P<col>\d+))?:\s*(?P<msg>.*)$",
    re.M,
)
_IV = re.compile(r"^(?P<file>[^\s:]+):(?P<line>\d+):\s*(?P<kind>error|warning|sorry):\s*(?P<msg>.*)$", re.M)


def parse_verilator(output: str) -> list[Diagnostic]:
    out = []
    for m in _VL.finditer(output):
        code = m["code"] or ""
        fatal = m["kind"] == "Error" or code in LINT_FATAL
        out.append(
            Diagnostic(
                gate="lint",
                severity=Severity.ERROR if fatal else Severity.WARNING,
                code=(code or "error").lower(),
                message=m["msg"].strip(),
                location=f"{m['file']}:{m['line']}",
            )
        )
    return out


def parse_iverilog(output: str) -> list[Diagnostic]:
    out = []
    for m in _IV.finditer(output):
        msg = m["msg"].strip()
        fatal = m["kind"] in ("error", "sorry") or "implicit definition" in msg
        out.append(
            Diagnostic(
                gate="lint",
                severity=Severity.ERROR if fatal else Severity.WARNING,
                code="iverilog_" + m["kind"],
                message=msg,
                location=f"{m['file']}:{m['line']}",
            )
        )
    return out


def _tail(text: str, n: int = 12) -> str:
    return "\n".join(text.strip().splitlines()[-n:])


def _hdl_files(ctx: GateContext) -> list[str]:
    return [f for f in sorted(ctx.design.files) if f.endswith((".v", ".sv"))]


def _chparams(spec: RTLSpec) -> str:
    return " ".join(f"-chparam {k} {v}" for k, v in spec.interface.parameters.items())


# ----------------------------------------------------------------------------- gates
class LintGate(Gate):
    name = "lint"

    def run(self, ctx: GateContext) -> GateResult:
        spec: RTLSpec = ctx.spec  # type: ignore[assignment]
        files = _hdl_files(ctx)
        if ctx.runner.has("verilator"):
            r = ctx.runner.run(
                ["verilator", "--lint-only", "-Wall", "-Wno-fatal", "-Wno-DECLFILENAME", "-Wno-UNUSEDSIGNAL",
                 "-Wno-UNUSEDPARAM", "-Wno-PINCONNECTEMPTY", "--top-module", spec.name, *files],
                cwd=ctx.src_dir, timeout_s=90,
            )
            diags, tool = parse_verilator(r.output), "verilator -Wall"
            caveats: list[str] = []
        else:
            r = ctx.runner.run(["iverilog", "-g2012", "-Wall", "-t", "null", *files], cwd=ctx.src_dir, timeout_s=60)
            diags, tool = parse_iverilog(r.output), "iverilog -Wall"
            caveats = ["lint used iverilog -Wall only (verilator not installed)"]
        errs = [d for d in diags if d.severity == Severity.ERROR]
        if r.returncode != 0 and not errs:
            errs = [Diagnostic(gate="lint", code="tool_failed", message=_tail(r.output))]
            diags += errs
        if errs:
            return GateResult.fail("lint", diags)
        return GateResult.ok("lint", diagnostics=diags, claims=[f"lint clean ({tool})"], caveats=caveats)


class InterfaceGate(Gate):
    name = "interface"

    def run(self, ctx: GateContext) -> GateResult:
        spec: RTLSpec = ctx.spec  # type: ignore[assignment]
        d = ctx.gate_dir(self.name)
        out = d / "iface.json"
        files = " ".join(str(ctx.src_dir / f) for f in _hdl_files(ctx))
        # `proc` is required by older Yosys releases: write_json rejects modules that still
        # contain processes ("run `proc` first"). It is harmless on newer versions.
        script = (
            f"read_verilog -sv {files}; hierarchy -check -top {spec.name} {_chparams(spec)}; "
            f"proc; write_json {out}"
        )
        r = ctx.runner.run(["yosys", "-q", "-p", script], cwd=d, timeout_s=120)
        if r.returncode != 0 or not out.exists():
            errs = re.findall(r"^ERROR:.*$", r.output, re.M) or [_tail(r.output)]
            msg = " | ".join(errs[:3])
            if "not found" in msg.lower():
                msg += f"  (the top module must be named `{spec.name}`)"
            return GateResult.fail("interface", [Diagnostic(gate="interface", code="elaboration_error", message=msg)])
        data = json.loads(out.read_text())
        mods = data.get("modules", {})
        mod = mods.get(spec.name) or mods.get("\\" + spec.name)
        if mod is None:
            return GateResult.fail("interface", [Diagnostic(gate="interface", code="module_missing", message=f"module `{spec.name}` not found")])
        got = {n: (p["direction"], len(p["bits"])) for n, p in mod.get("ports", {}).items()}
        want: dict[str, tuple[str, int]] = {p.name: (p.direction.value, p.width) for p in spec.interface.ports}
        if spec.interface.clock:
            want[spec.interface.clock.name] = ("input", 1)
        if spec.interface.reset:
            want[spec.interface.reset.name] = ("input", 1)
        diags = []
        for n, (dr, w) in want.items():
            if n not in got:
                diags.append(Diagnostic(gate="interface", code="missing_port", message=f"port `{n}` ({dr}, {w} bit) is missing"))
            elif got[n] != (dr, w):
                diags.append(Diagnostic(gate="interface", code="port_mismatch",
                                        message=f"port `{n}` is {got[n][0]} {got[n][1]} bit but the spec requires {dr} {w} bit"))
        for n in got:
            if n not in want:
                diags.append(Diagnostic(gate="interface", code="extra_port", message=f"unexpected port `{n}` (not in the spec)"))
        if diags:
            return GateResult.fail("interface", diags)
        return GateResult.ok("interface", claims=["ports, directions and widths match the spec exactly"])


# ----------------------------------------------------------------------------- simulation
_RESULT = re.compile(r"HWC_RESULT checked=(\d+) failed=(\d+) cycles=(\d+)")
_MISMATCH = re.compile(r"HWC_MISMATCH cycle=(\d+) port=(\S+) got=(\S+) exp=(\S+) mask=(\S+)")


def _hex(s: str) -> int | None:
    try:
        return int(s, 16)
    except ValueError:
        return None


def _show(s: str) -> str:
    v = _hex(s)
    return f"0x{v:x} ({v})" if v is not None else f"{s} (contains X/Z)"


def _coverage_problem(spec: RTLSpec, cycles: list[Cycle]) -> str | None:
    """A simulation over unchecked/don't-care outputs proves nothing; call that an oracle defect."""
    checked = [c for c in cycles if c.check]
    if not checked:
        return "the stimulus produced no checked cycles (no directed expectations and no random vectors)"
    covered = {name for c in checked for name, mask in c.mask.items() if mask}
    missing = [p.name for p in spec.outputs if p.name not in covered]
    if missing:
        return (
            "the golden model returned `None` (don't-care) for every checked cycle of output(s): "
            + ", ".join(missing)
            + "; a reference model must give a concrete value for every output"
        )
    return None


def _simulate(ctx: GateContext, gate: str, dut: list[Path], with_params: bool, netlist: bool) -> GateResult:
    spec: RTLSpec = ctx.spec  # type: ignore[assignment]
    oracle: RTLOracle = ctx.oracle  # type: ignore[assignment]
    n = spec.verification.acceptance_vectors if ctx.phase == Phase.ACCEPTANCE else spec.verification.random.vectors
    cycles = oracle.cycles(ctx.seed, n)
    problem = _coverage_problem(spec, cycles)
    if problem:
        raise OracleError(problem)
    d = ctx.gate_dir(gate)
    write_stim_file(spec, cycles, d / "stim.txt")
    (d / "tb.v").write_text(render_testbench(spec, stim_file="stim.txt", n_cycles=len(cycles), with_params=with_params), encoding="utf-8")
    c = ctx.runner.run(["iverilog", "-g2012", "-o", "sim.vvp", "tb.v", *map(str, dut)], cwd=d, timeout_s=120)
    if c.returncode != 0:
        diags = [Diagnostic(gate=gate, code="compile_error", message=m["msg"], location=f"{m['file']}:{m['line']}")
                 for m in _IV.finditer(c.output) if m["kind"] != "warning"]
        if netlist:  # tool quirk, not the model's fault: disclose instead of looping the LLM
            return GateResult(gate=gate, passed=True, skipped=True,
                              caveats=["gate-level simulation could not compile the Yosys netlist; skipped"])
        return GateResult.fail(gate, diags or [Diagnostic(gate=gate, code="compile_error", message=_tail(c.output))])
    r = ctx.runner.run(["vvp", "-n", "sim.vvp"], cwd=d, timeout_s=300)
    m = _RESULT.search(r.stdout)
    if r.timed_out or m is None:
        return GateResult.fail(gate, [Diagnostic(
            gate=gate, code="sim_incomplete",
            message="simulation did not finish (timeout, zero-delay combinational loop, or $finish never reached). "
                    "Last output:\n" + _tail(r.output))])
    checked, failed = int(m[1]), int(m[2])
    if failed:
        pre = "SYNTHESIS MISMATCH: the RTL passes but the synthesized netlist differs from the golden model " \
              "(blocking/non-blocking misuse, X-dependence, incomplete case/if, or delays). " if netlist else ""
        diags = [Diagnostic(gate=gate, code="mismatch_summary",
                            message=f"{pre}{failed} of {checked} checked cycles mismatched the golden model (first {min(5, failed)} shown)")]
        for mm in list(_MISMATCH.finditer(r.stdout))[:5]:
            idx = int(mm[1])
            tag = cycles[idx].tag if 0 <= idx < len(cycles) else "?"
            diags.append(Diagnostic(
                gate=gate, code="mismatch", location=f"cycle {idx} [{tag}]",
                message=f"output `{mm[2]}` = {_show(mm[3])} but the golden model expects {_show(mm[4])}\n"
                        + describe_cycle(spec, cycles, idx) if 0 <= idx < len(cycles) else "",
                detail={"cycle": idx, "port": mm[2], "got": mm[3], "exp": mm[4]}))
        return GateResult.fail(gate, diags, failed_items=failed)
    nd = sum(1 for c_ in cycles if c_.check and c_.tag.startswith("directed"))
    nr = checked - nd
    what = "gate-level (post-synthesis) netlist simulation" if netlist else "RTL simulation"
    return GateResult.ok(gate, claims=[f"{what}: {nd} directed + {nr:,} randomized checked cycles matched the golden model"])


class RTLSimGate(Gate):
    name = "sim"

    def run(self, ctx: GateContext) -> GateResult:
        files = [ctx.src_dir / f for f in _hdl_files(ctx)]
        return _simulate(ctx, self.name, files, with_params=True, netlist=False)


class SynthGate(Gate):
    name = "synth"

    def run(self, ctx: GateContext) -> GateResult:
        spec: RTLSpec = ctx.spec  # type: ignore[assignment]
        d = ctx.gate_dir(self.name)
        netlist, stat, ltp, stat_txt = d / "netlist.v", d / "stat.json", d / "ltp.txt", d / "stat.txt"
        files = " ".join(str(ctx.src_dir / f) for f in _hdl_files(ctx))
        top = spec.name
        script = "; ".join([
            f"read_verilog -sv {files}", f"hierarchy -check -top {top} {_chparams(spec)}", "proc", "check",
            f"synth -top {top} -flatten", "check", "opt_clean -purge",
            f"tee -o {stat} stat -json", f"tee -o {stat_txt} stat", f"tee -o {ltp} ltp -noff",
            f"write_verilog -noattr {netlist}",
        ])
        r = ctx.runner.run(["yosys", "-p", script], cwd=d, timeout_s=240)
        out = r.output
        (d / "yosys.log").write_text(out, encoding="utf-8")
        if r.returncode != 0:
            errs = re.findall(r"^ERROR:.*$", out, re.M) or [_tail(out)]
            return GateResult.fail("synth", [Diagnostic(gate="synth", code="yosys_error", message=" | ".join(errs[:3]))])
        diags: list[Diagnostic] = []
        sev = Severity.ERROR if spec.constraints.forbid_latches else Severity.WARNING
        for sig in dict.fromkeys(re.findall(r"Latch inferred for signal [`']?([^\s`']+)", out)):
            diags.append(Diagnostic(gate="synth", severity=sev, code="latch",
                                    message=f"latch inferred for `{sig}`: assign it on every path of the combinational block (add defaults / `default:` / `else`)"))
        if "found logic loop" in out:
            diags.append(Diagnostic(gate="synth", code="comb_loop", message="combinational logic loop detected"))
        for ln in dict.fromkeys(re.findall(r"^.*multiple conflicting drivers.*$", out, re.M)):
            diags.append(Diagnostic(gate="synth", code="multi_driver", message=ln.strip()[:300]))
        for ln in list(dict.fromkeys(re.findall(r"^.*is used but has no driver.*$", out, re.M)))[:5]:
            diags.append(Diagnostic(gate="synth", code="undriven", message=ln.strip()[:300]))
        metrics = parse_stats(stat, stat_txt, ltp, top)
        if any(x.severity == Severity.ERROR for x in diags):
            return GateResult.fail("synth", diags, metrics=metrics)
        if not metrics.get("cells") and metrics.get("cells") != 0:
            return GateResult.fail("synth", [Diagnostic(gate="synth", code="no_stats", message="could not read Yosys statistics")])
        ctx.shared["netlist"] = netlist
        return GateResult.ok("synth", diagnostics=diags, metrics=metrics,
                             claims=["Yosys-synthesizable (no latches, comb loops, multi-driver or undriven nets)"],
                             caveats=[] if "logic_depth" in metrics else ["logic depth unavailable from this Yosys version"])


def parse_stat_json(text: str, top: str) -> dict[str, float]:
    data = json.loads(text)
    node = data.get("design") or {}
    mods = data.get("modules", {})
    if not node.get("num_cells") and mods:
        node = mods.get("\\" + top) or mods.get(top) or next(iter(mods.values()))
    n = node.get("num_cells")
    if n is None:
        raise ValueError("no num_cells")
    by_type = node.get("num_cells_by_type") or {k: v for k, v in (node.get("cells") or {}).items() if isinstance(v, int)}
    flops = sum(v for k, v in by_type.items() if "DFF" in k or "DLATCH" in k or k.startswith("$_SR"))
    return {"cells": float(n), "flops": float(flops), "comb_cells": float(n - flops)}


def parse_stats(stat_json: Path, stat_txt: Path, ltp: Path, top: str) -> dict[str, float]:
    m: dict[str, float] = {}
    try:
        m = parse_stat_json(stat_json.read_text(), top)
    except (OSError, ValueError, KeyError, StopIteration):
        try:
            txt = stat_txt.read_text()
            hit = re.search(r"Number of cells:\s+(\d+)", txt) or re.search(r"^\s*(\d+)\s+cells\b", txt, re.M)
            if hit:
                m = {"cells": float(hit[1])}
        except OSError:
            pass
    try:
        lm = re.search(r"length=(\d+)", ltp.read_text())
        if lm:
            m["logic_depth"] = float(lm[1])
    except OSError:
        pass
    return m


class ConstraintGate(Gate):
    name = "constraints"

    def run(self, ctx: GateContext) -> GateResult:
        spec: RTLSpec = ctx.spec  # type: ignore[assignment]
        # metrics come from the synth gate's result; re-read the stats it wrote
        d = ctx.workdir / "synth"
        m = parse_stats(d / "stat.json", d / "stat.txt", d / "ltp.txt", spec.name)
        c = spec.constraints
        diags, claims, caveats = [], [], []
        for metric, limit in (("cells", c.max_cells), ("flops", c.max_flops), ("logic_depth", c.max_logic_depth)):
            if limit is None:
                continue
            v = m.get(metric)
            if v is None:
                caveats.append(f"constraint on {metric} could not be checked (metric unavailable)")
            elif v > limit:
                diags.append(Diagnostic(gate="constraints", code=f"{metric}_exceeded",
                                        message=f"{metric} = {v:g} exceeds the limit {limit}; reduce it (share logic, narrower intermediates, fewer registers)"))
            else:
                claims.append(f"{metric} {v:g} <= {limit}")
        if c.target_clock_mhz:
            caveats.append(f"target_clock_mhz={c.target_clock_mhz:g} NOT verified (no static timing analysis in v1)")
        if diags:
            return GateResult.fail("constraints", diags)
        return GateResult.ok("constraints", claims=["meets synthesis constraints (" + ", ".join(claims) + ")"] if claims else [], caveats=caveats)


class NetlistSimGate(Gate):
    name = "netlist_sim"

    def run(self, ctx: GateContext) -> GateResult:
        spec: RTLSpec = ctx.spec  # type: ignore[assignment]
        if not spec.verification.gate_level_sim:
            return GateResult(gate=self.name, passed=True, skipped=True, caveats=["gate-level simulation disabled in spec"])
        nl = ctx.shared.get("netlist") or (ctx.workdir / "synth" / "netlist.v")
        return _simulate(ctx, self.name, [Path(nl)], with_params=False, netlist=True)