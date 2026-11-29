"""Read a compiled netlist into normalized component/pin connectivity.

Toolchain output drifts: atopile emits JSON netlists, KiCad emits S-expression
netlists, address styles differ (`divider.r1`, `R1`, `r1`). This module accepts the
common shapes and normalizes them for structural checking. Anything it cannot
understand raises `NetlistFormatError` with the keys/shape it saw, so the failure is
actionable instead of a silent pass.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .sexpr import child, children, parse_sexpr, walk


class NetlistFormatError(ValueError):
    pass


def norm_component(value: str) -> str:
    """`divider.r1`, `R1`, `main/r1` -> `r1` (last path segment, casefolded)."""
    v = value.strip().strip('"')
    for sep in (".", "/", ":"):
        if sep in v:
            v = v.rsplit(sep, 1)[1]
    return v.casefold()


def norm_pin(value: str) -> str:
    """`p1`, `PIN 1`, `1` -> `1`; named pins are casefolded and kept."""
    v = value.strip().strip('"').casefold()
    m = re.fullmatch(r"(?:pin|p)[ _]?(\d+)", v)
    return m.group(1) if m else v


@dataclass(frozen=True)
class Node:
    component: str
    pin: str

    @property
    def key(self) -> tuple[str, str]:
        return (norm_component(self.component), norm_pin(self.pin))

    def render(self) -> str:
        return f"{self.component}.{self.pin}"


@dataclass
class ObservedNet:
    name: str
    nodes: list[Node]

    @property
    def members(self) -> set[tuple[str, str]]:
        return {n.key for n in self.nodes}


@dataclass
class Netlist:
    nets: list[ObservedNet]
    components: dict[str, set[str]] = field(default_factory=dict)  # normalized ref -> normalized pins
    source: str = ""

    @property
    def pin_count(self) -> int:
        return sum(len(n.nodes) for n in self.nets)

    def index(self) -> dict[tuple[str, str], list[int]]:
        out: dict[tuple[str, str], list[int]] = {}
        for i, net in enumerate(self.nets):
            for node in net.nodes:
                out.setdefault(node.key, []).append(i)
        return out


# --------------------------------------------------------------------------- JSON
_STR_NODE = re.compile(r"^(?P<comp>[^\s.]+)\.(?P<pin>[^\s.]+)$")


def _first_str(obj: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for k in keys:
        v = obj.get(k)
        if isinstance(v, (str, int)) and str(v):
            return str(v)
    for k in keys:
        v = obj.get(k)
        if isinstance(v, dict):
            got = _first_str(v, ("ref", "name", "address", "instance", "number", "id"))
            if got:
                return got
    return None


def _node_from_dict(obj: dict[str, Any]) -> Node | None:
    comp = _first_str(obj, ("component", "ref", "instance", "address", "designator", "path"))
    pin = _first_str(obj, ("pin", "pad", "pin_name", "pin_number", "number"))
    if comp and pin:
        return Node(comp, pin)
    return None


def _nodes(value: Any) -> list[Node]:
    out: list[Node] = []
    if isinstance(value, list):
        for item in value:
            out.extend(_nodes(item))
    elif isinstance(value, str):
        m = _STR_NODE.match(value.strip())
        if m:
            out.append(Node(m["comp"], m["pin"]))
    elif isinstance(value, dict):
        node = _node_from_dict(value)
        if node is not None:
            out.append(node)
        else:
            for key in ("nodes", "members", "connections", "pins", "pads"):
                if key in value:
                    out.extend(_nodes(value[key]))
                    break
    return out


def _net_entries(raw: Any) -> list[tuple[str, list[Node]]]:
    out: list[tuple[str, list[Node]]] = []
    if isinstance(raw, list):
        for i, entry in enumerate(raw):
            if isinstance(entry, dict):
                name = _first_str(entry, ("name", "net", "net_name", "netname", "id")) or f"net_{i + 1}"
                members: Any = None
                for key in ("nodes", "members", "connections", "pins", "pads"):
                    if key in entry:
                        members = entry[key]
                        break
                out.append((name, _nodes(members)))
            elif isinstance(entry, str):
                out.append((f"net_{i + 1}", _nodes(entry)))
    elif isinstance(raw, dict):
        for name, entry in raw.items():
            if isinstance(entry, list):
                nodes = _nodes(entry)
            elif isinstance(entry, dict):
                nodes = []
                for key in ("nodes", "members", "connections", "pins", "pads"):
                    if key in entry:
                        nodes = _nodes(entry[key])
                        break
            elif isinstance(entry, str):
                nodes = _nodes(entry)
            else:
                nodes = []
            out.append((str(name), nodes))
    return out


def _json_components(data: dict[str, Any]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    raw = data.get("components")
    if isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            name = _first_str(entry, ("ref", "instance", "address", "component", "designator", "path"))
            if not name:
                continue
            pins: set[str] = set()
            for key in ("pins", "pads", "nodes"):
                val = entry.get(key)
                if isinstance(val, list):
                    for p in val:
                        if isinstance(p, dict):
                            got = _first_str(p, ("pin", "pad", "number", "name", "id"))
                        else:
                            got = str(p)
                        if got:
                            pins.add(norm_pin(got))
                elif isinstance(val, dict):
                    for p in val:
                        pins.add(norm_pin(str(p)))
            out[norm_component(name)] = pins
    elif isinstance(raw, dict):
        for name, entry in raw.items():
            pins = set()
            if isinstance(entry, list):
                for p in entry:
                    pins.add(norm_pin(str(p.get("pin") or p.get("number") or p) if isinstance(p, dict) else str(p)))
            elif isinstance(entry, dict):
                for key in ("pins", "pads"):
                    val = entry.get(key)
                    if isinstance(val, (list, dict)):
                        pins.update(norm_pin(str(p.get("pin") or p.get("number") or p) if isinstance(p, dict) else str(p)) for p in (val if isinstance(val, list) else val.keys()))
            out[norm_component(name)] = pins
    return out


def _finish(nets: list[ObservedNet], components: dict[str, set[str]], source: str) -> Netlist:
    nets = [ObservedNet(n.name, n.nodes) for n in nets if n.nodes]
    if not nets:
        raise NetlistFormatError("netlist contains no nets with pins")
    inferred: dict[str, set[str]] = {}
    for net in nets:
        for node in net.nodes:
            inferred.setdefault(node.key[0], set()).add(node.key[1])
    for comp, pins in inferred.items():
        components.setdefault(comp, set()).update(pins)
    return Netlist(nets=nets, components=components, source=source)


def parse_netlist_json(text: str, source: str = "") -> Netlist:
    try:
        data = json.loads(text)
    except ValueError as e:
        raise NetlistFormatError(f"netlist JSON is invalid: {e}") from e
    if not isinstance(data, dict):
        raise NetlistFormatError("netlist JSON must be an object")
    raw = data.get("nets")
    if raw is None and isinstance(data.get("netlist"), dict):
        raw = data["netlist"].get("nets")
    if raw is None:
        raise NetlistFormatError(
            "netlist JSON has no 'nets' key (top-level keys: " + ", ".join(sorted(data)[:12]) + ")"
        )
    return _finish(
        [ObservedNet(name, nodes) for name, nodes in _net_entries(raw)],
        _json_components(data),
        source,
    )


# --------------------------------------------------------------------------- KiCad S-expr
def parse_netlist_sexpr(text: str, source: str = "") -> Netlist:
    try:
        tree = parse_sexpr(text)
    except ValueError as e:
        raise NetlistFormatError(f"netlist S-expression is invalid: {e}") from e
    nets: list[ObservedNet] = []
    for net in walk(tree, "net"):
        name_node = child(net, "name")
        if name_node and len(name_node) > 1:
            name = str(name_node[1])
        elif len(net) > 1 and isinstance(net[1], str) and net[1] not in ("code",):
            name = net[1]
        else:
            name = f"net_{len(nets) + 1}"
        nodes: list[Node] = []
        for nd in children(net, "node"):
            ref = child(nd, "ref") or child(nd, "component")
            pin = child(nd, "pin")
            if ref and pin and len(ref) > 1 and len(pin) > 1:
                nodes.append(Node(str(ref[1]), str(pin[1])))
        if nodes:
            nets.append(ObservedNet(name, nodes))
    comps: dict[str, set[str]] = {}
    for comp in walk(tree, "comp"):
        ref = child(comp, "ref")
        if ref and len(ref) > 1:
            comps.setdefault(norm_component(str(ref[1])), set())
    return _finish(nets, comps, source)


def parse_netlist_text(text: str, source: str = "") -> Netlist:
    stripped = text.lstrip("\ufeff \t\r\n")
    if stripped.startswith(("{", "[")):
        return parse_netlist_json(stripped, source)
    if stripped.startswith("("):
        return parse_netlist_sexpr(stripped, source)
    raise NetlistFormatError(
        "unrecognized netlist format: expected JSON ('{' / '[') or a KiCad S-expression ('('), "
        f"got {stripped[:60]!r}"
    )


def load_netlist(path: Path) -> Netlist:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        raise NetlistFormatError(f"cannot read netlist {path}: {e}") from e
    return parse_netlist_text(text, source=str(path))
