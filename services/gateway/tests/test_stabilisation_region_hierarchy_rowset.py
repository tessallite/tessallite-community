"""A flat region attribute is not its own MDSCHEMA_DIMENSIONS row.

Field-list grouping (default on) collapses standalone attributes into the
``[Dimensions]`` group. The attribute's identity is ``[Dimensions].[region]``
on MDSCHEMA_HIERARCHIES. CHANNEL_AND_TEST_CATALOGUE requires hierarchy and
member identity on XMLA Discover; H-080 requires that metadata be compared,
not treated as present because HTTP succeeded.

This does not execute a live gateway and does not change grouping.
"""
from __future__ import annotations

import sys
from pathlib import Path
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.dax.mdschema import build_discover_response


_REGION = {
    "name": "region",
    "display_name": "Region",
    "is_time_dim": False,
}
_MEASURE = {"name": "budget_amount"}
_CATALOG = "acme-demo__project1__budget_vs_actual"


def _values(xml: str, column: str) -> list[str]:
    root = ET.fromstring(xml)
    return [
        element.text
        for element in root.iter()
        if element.tag.split("}")[-1] == column and element.text
    ]


def test_region_is_listed_on_hierarchies_not_as_its_own_dimension() -> None:
    dimensions = build_discover_response(
        "MDSCHEMA_DIMENSIONS", _CATALOG, "model-1", [_MEASURE], [_REGION],
    )
    hierarchies = build_discover_response(
        "MDSCHEMA_HIERARCHIES", _CATALOG, "model-1", [_MEASURE], [_REGION],
    )
    dimension_names = _values(dimensions, "DIMENSION_NAME")
    assert dimension_names == ["Dimensions", "Measures"]
    assert "region" not in dimension_names
    assert "region" in _values(hierarchies, "HIERARCHY_NAME")
    assert "[Dimensions].[region]" in _values(hierarchies, "HIERARCHY_UNIQUE_NAME")
