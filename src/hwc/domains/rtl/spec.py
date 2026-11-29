"""RTL spec schema. SACRED. Cycle contract: inputs change after a rising edge; outputs are sampled
just before the next rising edge; a registered output shows state from *previous* edges."""

from __future__ import annotations

import re
from enum import Enum
from typing import Literal

from pydantic import Field, field_validator, model_validator

from ...spec.base import SpecBase, StrictModel

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_KEYWORDS = frozenset(
    """always and assign automatic begin buf case casex casez cell cmos default defparam disable edge else end
    endcase endfunction endgenerate endmodule endprimitive endspecify endtable endtask event for force forever
    fork function generate genvar if initial inout input integer join localparam macromodule module nand
    negedge nmos nor not or output parameter pmos posedge primitive pulldown pullup real realtime reg release
    repeat signed specify supply0 supply1 table task time tri unsigned wait wand while wire wor xnor xor logic
    bit byte int string class interface package program type""".split()
)


def _check_ident(name: str, what: str) -> str:
    if not _IDENT.match(name):
        raise ValueError(f"{what} '{name}' is not a valid Verilog identifier")
    if name in _KEYWORDS:
        raise ValueError(f"{what} '{name}' is a reserved word")
    if name.startswith("hwc_"):
        raise ValueError(f"{what} '{name}': the 'hwc_' prefix is reserved for the test harness")
    return name


class Direction(str, Enum):
    INPUT = "input"
    OUTPUT = "output"


class Port(StrictModel):
    name: str
    direction: Direction
    width: int = Field(1, ge=1, le=1024)
    description: str = ""

    @field_validator("name")
    @classmethod
    def _n(cls, v: str) -> str:
        return _check_ident(v, "port name")


class Clock(StrictModel):
    name: str = "clk"
    period_ns: float = Field(10.0, gt=0)

    @field_validator("name")
    @classmethod
    def _n(cls, v: str) -> str:
        return _check_ident(v, "clock name")


class Reset(StrictModel):
    name: str = "rst_n"
    active_low: bool = True
    synchronous: bool = True

    @field_validator("name")
    @classmethod
    def _n(cls, v: str) -> str:
        return _check_ident(v, "reset name")


class Interface(StrictModel):
    parameters: dict[str, int] = Field(default_factory=dict)
    clock: Clock | None = None  # implicit port; do NOT repeat it under `ports`
    reset: Reset | None = None  # implicit port; do NOT repeat it under `ports`
    ports: list[Port] = Field(min_length=1)

    @field_validator("parameters")
    @classmethod
    def _p(cls, v: dict[str, int]) -> dict[str, int]:
        for k, val in v.items():
            _check_ident(k, "parameter name")
            if val < 1:
                raise ValueError(f"parameter {k} must be >= 1")
        return v


class Behavior(StrictModel):
    kind: Literal["combinational", "sequential"]
    summary: str
    rules: list[str] = Field(min_length=1)
    reset_behavior: str = ""


class Constraints(StrictModel):
    max_cells: int | None = Field(None, ge=1)
    max_flops: int | None = Field(None, ge=0)
    max_logic_depth: int | None = Field(None, ge=1)
    target_clock_mhz: float | None = Field(None, gt=0)  # recorded; NOT enforced without STA (see HANDOFF)
    forbid_latches: bool = True


class Step(StrictModel):
    """One clock cycle. Unmentioned inputs keep their previous value (0 at test start);
    the reset input defaults to deasserted. `expect` = outputs sampled before the edge."""

    inputs: dict[str, int] = Field(default_factory=dict)  # raw port levels (reset: raw level)
    expect: dict[str, int] = Field(default_factory=dict)


class DirectedTest(StrictModel):
    name: str = ""
    steps: list[Step] = Field(min_length=1)


class RandomCfg(StrictModel):
    vectors: int = Field(1000, ge=0, le=1_000_000)
    segment_length: int = Field(200, ge=1)
    reset_probability: float = Field(0.02, ge=0, le=1)


class Verification(StrictModel):
    directed: list[DirectedTest] = Field(default_factory=list)
    random: RandomCfg = Field(default_factory=RandomCfg)
    acceptance_vectors: int = Field(5000, ge=1, le=5_000_000)
    reset_cycles: int = Field(3, ge=1, le=64)
    gate_level_sim: bool = True

    @model_validator(mode="after")
    def _has_feedback_checks(self) -> "Verification":
        # A run with no checked cycles is not evidence. Hidden acceptance is always random,
        # so feedback also needs either concrete directed expectations or random vectors.
        if not any(step.expect for test in self.directed for step in test.steps) and self.random.vectors < 1:
            raise ValueError(
                "verification needs at least one directed `expect` value or random.vectors >= 1; "
                "otherwise the feedback phase has no checked cycles"
            )
        return self


class RTLSpec(SpecBase):
    domain: Literal["rtl"] = "rtl"
    interface: Interface
    behavior: Behavior
    constraints: Constraints = Field(default_factory=Constraints)
    verification: Verification = Field(default_factory=Verification)

    @model_validator(mode="after")
    def _cross(self) -> "RTLSpec":
        _check_ident(self.name, "module name")
        itf, beh = self.interface, self.behavior
        names = [p.name for p in itf.ports]
        if itf.clock:
            names.append(itf.clock.name)
        if itf.reset:
            names.append(itf.reset.name)
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            raise ValueError(f"duplicate port names {dup} (clock/reset are implicit ports; don't list them under ports)")
        if not any(p.direction == Direction.OUTPUT for p in itf.ports):
            raise ValueError("at least one output port is required")
        if beh.kind == "sequential":
            if itf.clock is None:
                raise ValueError("sequential behavior requires interface.clock")
            if itf.reset is None:
                raise ValueError("v1: sequential designs must declare interface.reset")
        elif itf.clock or itf.reset:
            raise ValueError("combinational behavior must not declare clock/reset")
        in_w = {p.name: p.width for p in itf.ports if p.direction == Direction.INPUT}
        out_w = {p.name: p.width for p in itf.ports if p.direction == Direction.OUTPUT}
        for t in self.verification.directed:
            for i, st in enumerate(t.steps):
                where = f"directed test '{t.name}' step {i}"
                for k, v in st.inputs.items():
                    if itf.reset and k == itf.reset.name:
                        if v not in (0, 1):
                            raise ValueError(f"{where}: reset level must be 0 or 1")
                    elif k not in in_w:
                        raise ValueError(f"{where}: unknown input '{k}'")
                    elif not 0 <= v < (1 << in_w[k]):
                        raise ValueError(f"{where}: value {v} does not fit {in_w[k]}-bit input '{k}'")
                for k, v in st.expect.items():
                    if k not in out_w:
                        raise ValueError(f"{where}: unknown output '{k}' in expect")
                    if not 0 <= v < (1 << out_w[k]):
                        raise ValueError(f"{where}: expected {v} does not fit {out_w[k]}-bit output '{k}'")
        return self

    # convenience accessors
    @property
    def inputs(self) -> list[Port]:
        return [p for p in self.interface.ports if p.direction == Direction.INPUT]

    @property
    def outputs(self) -> list[Port]:
        return [p for p in self.interface.ports if p.direction == Direction.OUTPUT]

    @property
    def reset_asserted(self) -> int:
        r = self.interface.reset
        return 0 if (r and r.active_low) else 1

    @property
    def reset_idle(self) -> int:
        return 1 - self.reset_asserted