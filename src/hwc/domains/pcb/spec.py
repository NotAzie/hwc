"""PCB spec schema. SACRED: connectivity is the contract; net names are presentation.

The spec is the source of truth for *what connects to what*. A design compiles to a
netlist, and the oracle compares that netlist against these declarations exactly:
declared members must share one net, distinct declared nets must never merge.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import Field, field_validator, model_validator

from ...spec.base import SpecBase, StrictModel

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# A value written as an interval already satisfies atopile; otherwise `tolerance` supplies one.
VALUE_INTERVAL_TOKENS = ("+/-", "within", "~")


def _ident(name: str, what: str) -> str:
    if not _IDENT.match(name):
        raise ValueError(f"{what} '{name}' is not a valid atopile identifier")
    return name


def _pin_name(value: str) -> str:
    v = value.strip()
    if not v or re.search(r"\s", v):
        raise ValueError(f"pin name '{value}' must be a non-empty token without whitespace")
    return v


class Board(StrictModel):
    layers: int = Field(2, ge=1, le=64, description="copper layers")
    thickness_mm: float = Field(1.6, gt=0, le=10)
    max_size_mm: tuple[float, float] | None = None  # (width, height)
    min_trace_mm: float = Field(0.2, gt=0, le=10)
    min_clearance_mm: float = Field(0.2, gt=0, le=10)
    min_drill_mm: float = Field(0.3, gt=0, le=10)

    @field_validator("max_size_mm")
    @classmethod
    def _size(cls, v: tuple[float, float] | None) -> tuple[float, float] | None:
        if v is not None and (v[0] <= 0 or v[1] <= 0):
            raise ValueError("max_size_mm must be (width, height) with positive values")
        return v


class Component(StrictModel):
    instance: str  # the variable name in .ato; the connectivity contract uses it
    part: str  # atopile class to import, e.g. Resistor / Capacitor
    reference: str = ""  # designator the compiled board will carry (KiCad identifies parts this way)
    value: str = ""
    tolerance: str = ""  # e.g. "1%"; required with an exact value because atopile picks intervals
    pins: list[str] = Field(min_length=1)

    @field_validator("instance")
    @classmethod
    def _inst(cls, v: str) -> str:
        return _ident(v, "component instance")

    @field_validator("part")
    @classmethod
    def _part(cls, v: str) -> str:
        return _ident(v, "component class")

    @field_validator("value", "tolerance")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()

    @model_validator(mode="after")
    def _value_tolerance(self) -> "Component":
        if self.value and not self.tolerance and not any(t in self.value for t in VALUE_INTERVAL_TOKENS):
            raise ValueError(
                f"component '{self.instance}': `tolerance` is required when `value` is an exact "
                f"quantity (got value '{self.value}'); atopile part picking rejects exact values. "
                "Use `tolerance: 1%` or write the value as an interval."
            )
        if self.tolerance and not self.value:
            raise ValueError(f"component '{self.instance}': `tolerance` requires a `value`")
        return self

    @field_validator("pins")
    @classmethod
    def _pins(cls, v: list[str]) -> list[str]:
        out = [_pin_name(p) for p in v]
        dup = sorted({p for p in out if out.count(p) > 1})
        if dup:
            raise ValueError(f"duplicate pin names {dup}")
        return out


class Member(StrictModel):
    component: str
    pin: str


class Net(StrictModel):
    name: str
    members: list[Member] = Field(min_length=1)
    kind: Literal["signal", "power", "ground"] = "signal"
    voltage: float = Field(0.0, ge=0)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        return _ident(v, "net name")


class PCBVerification(StrictModel):
    require_layout: bool = True  # a PCB run without a board cannot claim DRC
    require_erc: bool = True
    require_drc: bool = True
    exhaustive_pins: bool = True  # every declared pin must be connected
    exhaustive_nets: bool = False  # every compiled net must be declared


class PCBSpec(SpecBase):
    domain: Literal["pcb"] = "pcb"
    board: Board = Field(default_factory=Board)
    components: list[Component] = Field(min_length=1)
    nets: list[Net] = Field(min_length=1)
    verification: PCBVerification = Field(default_factory=PCBVerification)

    @model_validator(mode="after")
    def _cross(self) -> "PCBSpec":
        _ident(self.name, "module name")
        insts = [c.instance for c in self.components]
        dup = sorted({i for i in insts if insts.count(i) > 1})
        if dup:
            raise ValueError(f"duplicate component instances {dup}")
        refs = [c.reference for c in self.components if c.reference]
        dup_refs = sorted({r for r in refs if refs.count(r) > 1})
        if dup_refs:
            raise ValueError(f"duplicate component references {dup_refs}")

        by_inst = {c.instance: c for c in self.components}
        net_names = [n.name for n in self.nets]
        dup_nets = sorted({n for n in net_names if net_names.count(n) > 1})
        if dup_nets:
            raise ValueError(f"duplicate net names {dup_nets}")

        owner: dict[tuple[str, str], str] = {}
        for net in self.nets:
            seen: set[tuple[str, str]] = set()
            for m in net.members:
                comp = by_inst.get(m.component)
                if comp is None:
                    raise ValueError(f"net '{net.name}': unknown component '{m.component}'")
                if m.pin not in comp.pins:
                    raise ValueError(
                        f"net '{net.name}': component '{m.component}' has no pin '{m.pin}' "
                        f"(declared pins: {comp.pins})"
                    )
                key = (m.component, m.pin)
                if key in seen:
                    raise ValueError(f"net '{net.name}': member {m.component}.{m.pin} listed twice")
                seen.add(key)
                other = owner.get(key)
                if other is not None:
                    raise ValueError(
                        f"pin {m.component}.{m.pin} is declared on two nets ('{other}' and '{net.name}'); "
                        "two nets sharing a pin is a short"
                    )
                owner[key] = net.name
            if net.kind == "power" and net.voltage <= 0:
                raise ValueError(f"power net '{net.name}' needs voltage > 0")
            if net.kind == "ground" and net.voltage != 0:
                raise ValueError(f"ground net '{net.name}' must have voltage 0")

        if any(n.kind == "power" for n in self.nets) and not any(n.kind == "ground" for n in self.nets):
            raise ValueError("a power net requires at least one ground net")
        return self

    @property
    def power_nets(self) -> list[Net]:
        return [n for n in self.nets if n.kind == "power"]

    @property
    def ground_nets(self) -> list[Net]:
        return [n for n in self.nets if n.kind == "ground"]
