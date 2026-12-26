"""Cardinality columns of the XMLA schema rowsets (Bug-11479).

MS-SSAS reports member counts in DIMENSION_CARDINALITY, HIERARCHY_CARDINALITY
and LEVEL_CARDINALITY; the [Measures] dimension counts its measures. The SSAS
reference on the Excel test PC reports [Measures] 2 for two measures.
"""
from __future__ import annotations

from src.dax import mdschema as ms
from src.dax.cube_model import build_cube_dimensions

_DIMS = [{"name": "country_code"}, {"name": "channel_name"}]
_MEASURES = [{"name": "base_amount"}, {"name": "fee"}, {"name": "secret", "is_hidden": True}]
# A cached browse: six countries, two channels.
_MEMBERS = {
    "country_code": {"members": [{"name": c} for c in ("AE", "DE", "EG", "FR", "GB", "US")]},
    "channel_name": {"members": [{"name": c} for c in ("POS", "Web")]},
}


def _measures_rows(rows):
    return next(r for r in rows if r["DIMENSION_UNIQUE_NAME"] == "[Measures]")


def test_measures_count_the_measures_the_measures_rowset_lists():
    cube = build_cube_dimensions(_DIMS, [])
    visible = len(ms._rows_measures("m", _MEASURES))
    assert visible == 2
    assert _measures_rows(ms._rows_dimensions("m", cube, {}, measures=_MEASURES))[
        "DIMENSION_CARDINALITY"] == "2"
    assert _measures_rows(ms._rows_hierarchies("m", cube, _MEASURES, {}, {}))[
        "HIERARCHY_CARDINALITY"] == "2"
    assert _measures_rows(ms._rows_levels("m", cube, {}, measures=_MEASURES))[
        "LEVEL_CARDINALITY"] == "2"


def test_a_folder_node_reports_its_largest_hierarchy_not_its_number_of_hierarchies():
    cube = build_cube_dimensions(_DIMS, [])
    group = next(r for r in ms._rows_dimensions("m", cube, _MEMBERS)
                 if r["DIMENSION_UNIQUE_NAME"] == "[Dimensions]")
    assert group["DIMENSION_CARDINALITY"] == "6"
    hierarchies = {r["HIERARCHY_NAME"]: r["HIERARCHY_CARDINALITY"]
                   for r in ms._rows_hierarchies("m", cube, _MEASURES, _MEMBERS, {})}
    assert hierarchies["country_code"] == "6" and hierarchies["channel_name"] == "2"
