from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError
from yaml.constructor import ConstructorError

from ..core.registry import get_plugin
from ..errors import SpecError
from .base import SpecBase


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader plus duplicate-key rejection: YAML must not silently overwrite a field."""


def _construct_mapping(loader: yaml.SafeLoader, node: yaml.Node, deep: bool = False) -> dict:
    mapping: dict = {}
    for key_node, value_node in node.value:  # type: ignore[attr-defined]
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as e:
            raise ConstructorError("while constructing a mapping", node.start_mark,
                                   "found an unhashable key", key_node.start_mark) from e
        if duplicate:
            raise SpecError(f"duplicate YAML key {key!r} at line {key_node.start_mark.line + 1}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictLoader.add_constructor("tag:yaml.org,2002:map", _construct_mapping)


def load_yaml(text: str) -> Any:
    """Parse YAML without silently discarding duplicate keys."""
    try:
        return yaml.load(text, Loader=_StrictLoader)
    except yaml.YAMLError as e:
        raise SpecError(f"invalid YAML: {e}") from e


def format_validation_error(e: ValidationError) -> str:
    return "\n".join(
        f"  {'.'.join(str(x) for x in err['loc']) or '<root>'}: {err['msg']}" for err in e.errors()
    )


def parse_spec_dict(data: dict[str, Any]) -> SpecBase:
    domain = data.get("domain")
    if not domain:
        raise SpecError("spec is missing required field 'domain'")
    plugin = get_plugin(str(domain))
    try:
        return plugin.spec_model.model_validate(data)
    except ValidationError as e:
        raise SpecError("invalid spec:\n" + format_validation_error(e)) from e


def parse_spec_text(text: str) -> SpecBase:
    data = load_yaml(text)
    if not isinstance(data, dict):
        raise SpecError("spec must be a YAML mapping")
    return parse_spec_dict(data)


def load_spec(path: Path) -> SpecBase:
    return parse_spec_text(Path(path).read_text(encoding="utf-8"))