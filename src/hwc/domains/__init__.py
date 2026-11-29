from __future__ import annotations


def load_builtin_domains() -> None:
    from ..core.registry import register_plugin
    from .cad import CADPlugin
    from .pcb import PCBPlugin
    from .rtl.plugin import RTLPlugin
    from .toy.plugin import ToyPlugin

    for cls in (RTLPlugin, ToyPlugin, PCBPlugin, CADPlugin):
        register_plugin(cls)