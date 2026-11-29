"""Stimulus construction and cycle assembly. Deterministic given (spec, seed, n)."""

from __future__ import annotations

import random
from dataclasses import dataclass
from pathlib import Path

from ...core.util import rand_value
from .spec import RTLSpec


@dataclass
class Segment:
    name: str
    steps: list[dict[str, int]]  # raw input levels per cycle (data inputs + reset if any)


@dataclass
class Cycle:
    inputs: dict[str, int]
    check: bool
    expect: dict[str, int]
    mask: dict[str, int]
    tag: str


def directed_segments(spec: RTLSpec) -> list[Segment]:
    itf = spec.interface
    segs: list[Segment] = []
    for i, t in enumerate(spec.verification.directed):
        state = {p.name: 0 for p in spec.inputs}
        steps: list[dict[str, int]] = []
        for st in t.steps:
            for k, v in st.inputs.items():
                if not (itf.reset and k == itf.reset.name):
                    state[k] = v
            vec = dict(state)
            if itf.reset:
                vec[itf.reset.name] = st.inputs.get(itf.reset.name, spec.reset_idle)
            steps.append(vec)
        segs.append(Segment(f"directed:{t.name or i}", steps))
    return segs


def random_segments(spec: RTLSpec, seed: int, n: int) -> list[Segment]:
    itf, rc = spec.interface, spec.verification.random
    rng = random.Random(seed)
    segs: list[Segment] = []
    remaining, k = n, 0
    while remaining > 0:
        length = min(rc.segment_length, remaining)
        steps: list[dict[str, int]] = []
        for i in range(length):
            vec = {p.name: rand_value(rng, p.width) for p in spec.inputs}
            if itf.reset:
                hit = i > 0 and rng.random() < rc.reset_probability
                vec[itf.reset.name] = spec.reset_asserted if hit else spec.reset_idle
            steps.append(vec)
        segs.append(Segment(f"random#{k}", steps))
        remaining -= length
        k += 1
    return segs


def assemble(spec: RTLSpec, segments: list[Segment], outputs: list[list[dict[str, int | None]]]) -> list[Cycle]:
    itf = spec.interface
    outs = spec.outputs
    cycles: list[Cycle] = []
    for seg, seg_out in zip(segments, outputs):
        if itf.reset:  # reset prologue: DUT-side only, unchecked; golden restarts via Model.reset()
            for _ in range(spec.verification.reset_cycles):
                vec = {p.name: 0 for p in spec.inputs}
                vec[itf.reset.name] = spec.reset_asserted
                cycles.append(Cycle(vec, False, {o.name: 0 for o in outs}, {o.name: 0 for o in outs}, f"{seg.name}:reset"))
        for vec, row in zip(seg.steps, seg_out):
            exp, msk = {}, {}
            for o in outs:
                v = row.get(o.name)
                exp[o.name] = 0 if v is None else v
                msk[o.name] = 0 if v is None else (1 << o.width) - 1
            cycles.append(Cycle(dict(vec), True, exp, msk, seg.name))
    return cycles


def write_stim_file(spec: RTLSpec, cycles: list[Cycle], path: Path) -> None:
    itf = spec.interface
    lines = []
    for c in cycles:
        f = [format(c.inputs[p.name], "x") for p in spec.inputs]
        if itf.reset:
            f.append(format(c.inputs[itf.reset.name], "x"))
        f.append("1" if c.check else "0")
        for o in spec.outputs:
            f += [format(c.expect.get(o.name, 0), "x"), format(c.mask.get(o.name, 0), "x")]
        lines.append(" ".join(f))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def describe_cycle(spec: RTLSpec, cycles: list[Cycle], idx: int, history: int = 3) -> str:
    def fmt(c: Cycle) -> str:
        return " ".join(f"{k}=0x{v:x}" for k, v in c.inputs.items())

    lines = [f"  inputs this cycle: {fmt(cycles[idx])}"]
    if spec.interface.clock:
        prev = [f"@{j}: {fmt(cycles[j])}" for j in range(max(0, idx - history), idx)]
        if prev:
            lines.append("  previous cycles: " + " | ".join(prev))
    return "\n".join(lines)