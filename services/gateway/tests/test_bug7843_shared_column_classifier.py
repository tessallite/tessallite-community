"""Bug-7843: the denominator re-query planner and the Execute evaluator must
classify result columns the same way.

The planner used ``[c for c in columns if c in dim_names_set]`` while the
evaluator also treated unknown non-numeric columns (for example a hierarchy
level alias) as dimensions. The planned partition keys then missed the keys
the evaluator looked up, and a "% of parent" cell over an average measure
rendered blank. Both now call ``mdx_execute.classify_result_columns``.

Test escape: planner and evaluator were tested separately with columns that
were all model dimensions. Guard: this file. Tier: T2.
"""
from __future__ import annotations

import inspect
import pytest

from src.dax import xmla_server
from src.dax.mdx_calc_members import CalcMember, plan_denominator_requeried
from src.dax.mdx_execute import classify_result_columns

_MEASURES = [{"name": "Amt", "default_agg": "avg"}]
_DIMS = [{"name": "Region"}, {"name": "City"}]
_COLUMNS = ["Region_lvl", "City", "Amt"]
_ROWS = [
    {"Region_lvl": "R1", "City": "A", "Amt": 10},
    {"Region_lvl": "R1", "City": "B", "Amt": 20},
    {"Region_lvl": "R2", "City": "C", "Amt": 30},
]


def test_undeclared_result_role_fails_without_inferring_from_rows():
    """GW3-07 / Bug-10757: result roles must come from declared metadata."""
    with pytest.raises(ValueError, match="no declared result role"):
        classify_result_columns(_COLUMNS, _ROWS, _MEASURES, _DIMS)


@pytest.mark.parametrize(
    "rows",
    [
        [{"Unmodeled": 12}],
        [{"Unmodeled": None}],
        [],
    ],
)
def test_undeclared_role_does_not_depend_on_numeric_null_or_empty_rows(rows):
    with pytest.raises(ValueError, match="no declared result role"):
        classify_result_columns(["Unmodeled"], rows, [], [])


def test_declared_hierarchy_alias_partitions_by_its_declared_dimension():
    dims, measures = classify_result_columns(
        _COLUMNS, _ROWS, _MEASURES, _DIMS,
        axis_aliases={"Region_lvl": "Region"},
    )
    assert dims == ["Region_lvl", "City"]
    assert measures == ["Amt"]


def test_declared_axis_alias_is_classified_as_its_source_dimension():
    dims, measures = classify_result_columns(
        ["ProductByRegion", "Sales"],
        [{"ProductByRegion": 101, "Sales": 10}],
        [{"name": "Sales"}],
        [{"name": "Product"}],
        axis_aliases={"ProductByRegion": "Product"},
    )
    assert dims == ["ProductByRegion"]
    assert measures == ["Sales"]


def test_planner_partitions_by_the_shared_classification():
    dims, _ = classify_result_columns(
        _COLUMNS, _ROWS, _MEASURES, _DIMS,
        axis_aliases={"Region_lvl": "Region"},
    )
    calc = CalcMember(
        name="PctPar",
        expression="[Measures].[Amt] / ([Measures].[Amt], [City].[City].Parent)",
        calc_type="pct_parent",
        base_measure="Amt",
        ref_member_parts=["City", "City"],
    )
    specs = plan_denominator_requeried([calc], _MEASURES, "m", dims, _ROWS)
    assert sorted(sp.partition_key for sp in specs) == [("R1",), ("R2",)]


def test_xmla_planner_uses_the_shared_classifier():
    src = inspect.getsource(xmla_server._handle_execute_body)  # Bug-6025: body of the Execute
    assert "classify_result_columns(" in src
    assert "_dim_cols = [c for c in columns if c in dim_names_set]" not in src
