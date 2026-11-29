"""Deterministic PCB oracle: the spec's netlist, not a model, is the source of truth.

No LLM is involved here by design. PCB correctness at this layer is structural and
electrical (who connects to whom, what is floating, which rails exist), so the oracle
is derived mechanically from the validated spec. That makes it strictly stronger than
the RTL golden-model arrangement, at the cost of not checking behavior (there is none).
"""

from __future__ import annotations

from typing import Any

from ...core.plugin import Oracle
from ...core.types import Diagnostic, Severity
from ...core.util import sha256_text
from .netlist import Netlist, norm_component, norm_pin
from .spec import Component, Member, PCBSpec

GATE = "connectivity"


class PCBOracle(Oracle):
    def __init__(self, spec: PCBSpec) -> None:
        self.spec = spec
        self._by_instance: dict[str, Component] = {c.instance: c for c in spec.components}
        self._aliases: dict[str, set[str]] = {
            c.instance: {norm_component(c.instance), norm_component(c.reference)} - {""}
            for c in spec.components
        }

    # ------------------------------------------------------------------ contract
    def fingerprint(self) -> str:
        return sha256_text(self.spec.canonical_json())

    def describe(self) -> dict[str, Any]:
        return {
            "kind": "spec-derived-connectivity-oracle",
            "components": len(self.spec.components),
            "nets": len(self.spec.nets),
            "power_nets": [n.name for n in self.spec.power_nets],
            "ground_nets": [n.name for n in self.spec.ground_nets],
        }

    def assurance(self) -> tuple[list[str], list[str]]:
        return (
            ["connectivity oracle is derived deterministically from the spec (no model in the loop)"],
            [
                "structural/electrical verification only: no signal integrity, thermal, EMC, "
                "component-value or footprint-pad-level checks",
            ],
        )

    # ------------------------------------------------------------------ checks
    def _member_keys(self, member: Member) -> set[tuple[str, str]]:
        pin = norm_pin(member.pin)
        return {(alias, pin) for alias in self._aliases[member.component]}

    def check(self, netlist: Netlist) -> tuple[list[Diagnostic], dict[str, float]]:
        """Compare compiled connectivity against the spec. One diagnostic per distinct problem."""
        index = netlist.index()
        diags: list[Diagnostic] = []
        mapped: dict[str, int] = {}

        for net in self.spec.nets:
            missing: list[Member] = []
            per_member: list[tuple[Member, set[int]]] = []
            indices: set[int] = set()
            for member in net.members:
                hits: set[int] = set()
                for key in self._member_keys(member):
                    hits.update(index.get(key, []))
                if not hits:
                    missing.append(member)
                else:
                    per_member.append((member, hits))
                    indices.update(hits)

            if missing:
                shown = ", ".join(m.component + "." + m.pin for m in missing[:8])
                diags.append(
                    Diagnostic(
                        gate=GATE,
                        code="missing_connection",
                        message=(
                            f"net '{net.name}': {shown} is not connected to anything in the compiled "
                            f"netlist. Connect it exactly as specified."
                        ),
                    )
                )
            if len(indices) > 1:
                detail = "; ".join(
                    f"{m.component}.{m.pin} -> {', '.join(netlist.nets[i].name for i in sorted(hits))}"
                    for m, hits in per_member
                )
                diags.append(
                    Diagnostic(
                        gate=GATE,
                        code="net_split",
                        message=(
                            f"the members of net '{net.name}' are split across {len(indices)} different "
                            f"nets ({detail}). They must all share one net."
                        ),
                    )
                )
            if len(indices) == 1:
                mapped[net.name] = next(iter(indices))

        by_index: dict[int, list[str]] = {}
        for name, idx in mapped.items():
            by_index.setdefault(idx, []).append(name)
        for idx, names in by_index.items():
            if len(names) > 1:
                diags.append(
                    Diagnostic(
                        gate=GATE,
                        code="nets_shorted",
                        message=(
                            f"nets {sorted(names)} are shorted together: they all compile to net "
                            f"'{netlist.nets[idx].name}'. Keep them electrically separate."
                        ),
                    )
                )

        # Every declared component must survive compilation.
        for comp in self.spec.components:
            if not (self._aliases[comp.instance] & set(netlist.components)):
                diags.append(
                    Diagnostic(
                        gate=GATE,
                        code="missing_component",
                        message=(
                            f"component '{comp.instance}' ({comp.part}) does not appear in the compiled "
                            "connectivity. Instantiate it with exactly that instance name"
                            + (
                                "; also set `reference` (e.g. R1) because a compiled board identifies parts "
                                "by designator, not by instance name"
                                if not comp.reference
                                else f" and keep designator {comp.reference}"
                            )
                            + "."
                        ),
                    )
                )

        declared_idx = set(mapped.values())
        extra = [n for i, n in enumerate(netlist.nets) if i not in declared_idx]
        if self.spec.verification.exhaustive_nets and extra:
            names = ", ".join(f"'{n.name}'" for n in extra[:8])
            diags.append(
                Diagnostic(
                    gate=GATE,
                    code="undeclared_nets",
                    message=(
                        f"the compiled netlist has {len(extra)} net(s) not declared in the spec: {names}. "
                        "Declare them (and their members) or set verification.exhaustive_nets: false."
                    ),
                )
            )

        metrics = {
            "nets": float(len(netlist.nets)),
            "components": float(len(netlist.components)),
            "pins_connected": float(netlist.pin_count),
            "declared_nets": float(len(self.spec.nets)),
            "undeclared_nets": float(len(extra)),
        }
        return diags, metrics

    def electrical(self, netlist: Netlist) -> tuple[list[Diagnostic], dict[str, float]]:
        """Spec-derived ERC used when atopile emits no KiCad schematic to run ERC on."""
        index = netlist.index()
        diags: list[Diagnostic] = []

        if self.spec.verification.exhaustive_pins:
            for comp in self.spec.components:
                floating = [
                    pin
                    for pin in comp.pins
                    if not any((alias, norm_pin(pin)) in index for alias in self._aliases[comp.instance])
                ]
                if floating:
                    diags.append(
                        Diagnostic(
                            gate="erc",
                            code="floating_pin",
                            message=(
                                f"component '{comp.instance}' has unconnected pin(s) "
                                f"{', '.join(floating)}; connect every pin or set "
                                "verification.exhaustive_pins: false."
                            ),
                        )
                    )

        observed = {n.key for net in netlist.nets for n in net.nodes}
        for rail in [*self.spec.power_nets, *self.spec.ground_nets]:
            members = {key for m in rail.members for key in self._member_keys(m)}
            if members and not (members & observed):
                diags.append(
                    Diagnostic(
                        gate="erc",
                        code="rail_unconnected",
                        severity=Severity.ERROR,
                        message=(
                            f"{rail.kind} net '{rail.name}' has no connection in the compiled netlist; "
                            "a power rail must reach its components."
                        ),
                    )
                )

        if any(n.kind == "power" for n in self.spec.nets) and not any(n.kind == "ground" for n in self.spec.nets):
            diags.append(
                Diagnostic(
                    gate="erc",
                    code="no_ground",
                    message="the design has power nets but no ground net",
                )
            )

        return diags, {"erc_violations": float(len(diags))}
