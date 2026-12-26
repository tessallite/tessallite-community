"""Shape checks shared by the ecosystem YAML parsers."""
from __future__ import annotations

class YamlStructureError(ValueError):
    """A decoded YAML field has the wrong structure for its format."""


def mapping_field(raw: dict, key: str, path: str, *, nullable: bool = False) -> dict:
    value = raw.get(key, {})
    if nullable and value is None:
        return {}
    if not isinstance(value, dict):
        raise YamlStructureError(f"{path}.{key} must be a mapping")
    return value


def list_items(raw: dict, key: str, path: str, kinds: tuple[type, ...] = (dict,)):
    """Yield checked items and their field paths. An absent list is empty."""
    value = raw.get(key, [])
    if not isinstance(value, list):
        raise YamlStructureError(f"{path}.{key} must be a list")
    names = {dict: "a mapping", str: "text"}
    for index, item in enumerate(value):
        item_path = f"{path}.{key}[{index}]"
        if not isinstance(item, kinds):
            expected = " or ".join(names[kind] for kind in kinds)
            raise YamlStructureError(f"{item_path} must be {expected}")
        yield item, item_path


def text_fields(raw: dict, path: str, *keys: str, nullable: bool = True) -> None:
    """Check text consumed by field lookup or SQL translation."""
    for key in keys:
        value = raw.get(key, "")
        if not isinstance(value, str) and not (value is None and nullable):
            raise YamlStructureError(f"{path}.{key} must be text")
