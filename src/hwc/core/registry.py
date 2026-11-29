from __future__ import annotations

from importlib import metadata
from typing import TYPE_CHECKING

from ..errors import SpecError

if TYPE_CHECKING:
    from .plugin import HardwareDomainPlugin

_REGISTRY: dict[str, type["HardwareDomainPlugin"]] = {}
_LOADED = False


def register_plugin(cls: type["HardwareDomainPlugin"]) -> type["HardwareDomainPlugin"]:
    _REGISTRY[cls.name] = cls
    return cls


def _load() -> None:
    global _LOADED
    if _LOADED:
        return
    _LOADED = True
    from ..domains import load_builtin_domains

    load_builtin_domains()
    for ep in metadata.entry_points(group="hwc.domains"):
        register_plugin(ep.load())


def available_plugins() -> dict[str, type["HardwareDomainPlugin"]]:
    _load()
    return dict(_REGISTRY)


def get_plugin(name: str) -> "HardwareDomainPlugin":
    _load()
    if name not in _REGISTRY:
        raise SpecError(f"unknown domain '{name}'. Registered: {sorted(_REGISTRY)}")
    return _REGISTRY[name]()