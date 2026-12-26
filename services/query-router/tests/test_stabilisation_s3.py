"""S3-02 through S3-05 pins against the rewrite helpers.

These call the existing query-router functions. They do not flip
aggregations_enabled and they do not rewrite the grouped payment hand bag.
Owned by the query-router suite, which supplies the real router namespace and
dependencies. A missing import fails closed; it is not a skip.
"""
from __future__ import annotations

from types import SimpleNamespace


def _load():
    from src.ir.logical_query import SemanticBindingError
    from shared.semantic.sql_nodes import render
    from src.rewrite.aggregate import _phys_node
    from src.rewrite.bare_aggregate import substitute_completed_aggregate
    from src.rewrite.calendar_support import _unaggregated_measure_occurrences
    from src.rewrite.source_sql import (
        _lift_period_figure_filters,
        _standalone_column_occurrences,
    )
    return {
        "SemanticBindingError": SemanticBindingError,
        "phys": lambda *args: render(_phys_node(*args)),
        "substitute": substitute_completed_aggregate,
        "occurrences": _unaggregated_measure_occurrences,
        "lift": _lift_period_figure_filters,
        "standalone": _standalone_column_occurrences,
    }


class _Col:
    def __init__(self, name: str) -> None:
        self.physical_col_name = name


def _item(**kwargs):
    defaults = {
        "classification": "passthrough",
        "inner_column": "region",
        "agg_function": None,
        "raw_text": "region",
        "alias": None,
        "composable": False,
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def _query(items, measures=()):
    return SimpleNamespace(
        logical_query=SimpleNamespace(
            select_expressions=items,
            input_dialect="postgres",
        ),
        resolved_measures=list(measures),
    )


def test_s3_02_wrapper_keeps_the_completed_value_and_refuses_an_early_filter() -> None:
    """Supported wrappers use the completed value. A figure filter is refused."""
    api = _load()
    completed = '"revenue__sum"'
    wrapped = {
        "ROUND(SUM(revenue), 2)": "ROUND",
        "CAST(SUM(revenue) AS NUMERIC)": "CAST",
        "ABS(SUM(revenue))": "ABS",
    }
    for raw, marker in wrapped.items():
        rendered = api["substitute"](raw, "revenue", completed)
        assert marker in rendered.upper()
        assert "revenue__sum" in rendered
        assert "SUM(" not in rendered.upper()
    bare = api["substitute"]("SUM(revenue)", "revenue", completed)
    assert bare.replace('"', "") == "revenue__sum"

    figure = SimpleNamespace(
        name="ytd_sales", variant_kind="ytd", hierarchy_id=None,
        variant_of_measure_id=None, date_dimension_column_id="date-id",
        date_dimension_uda_id=None,
    )
    logical = SimpleNamespace(
        grain=[],
        requested_dimensions=[],
        raw_query="SELECT ytd_sales",
        input_dialect="postgres",
        select_expressions=[],
        having_raw=None,
        has_unresolvable_where=False,
        protocol="jdbc",
    )
    blocked = SimpleNamespace(
        persona_date_surface=frozenset({"date-id"}),
        logical_query=logical,
        resolved_measures=[figure],
        resolved_filters=[SimpleNamespace(dimension_name="ytd_sales", mandatory=False)],
        resolved_dimensions=[],
        resolved_measure_filters=[],
    )
    try:
        api["lift"](blocked, {})
    except api["SemanticBindingError"] as exc:
        assert "completed period figure" in str(exc)
    else:
        raise AssertionError("a filter on the completed figure was accepted")

    allowed = SimpleNamespace(
        persona_date_surface=frozenset({"date-id"}),
        logical_query=logical,
        resolved_measures=[figure],
        resolved_filters=[SimpleNamespace(dimension_name="region", mandatory=False)],
        resolved_dimensions=[],
        resolved_measure_filters=[],
    )
    inner, outer = api["lift"](allowed, {})
    assert [item.dimension_name for item in inner] == ["region"]
    assert outer == []


def test_s3_03_output_positions_are_not_collapsed_to_grouping_keys() -> None:
    api = _load()
    items = [
        _item(raw_text="region", inner_column="region"),
        _item(classification="analytical", inner_column="revenue", agg_function="sum", raw_text="SUM(revenue)"),
        _item(raw_text="region", inner_column="region"),
    ]
    found = api["standalone"](_query(items))
    positions = [index for index, _item in found["region"]]
    assert positions == [0, 2]
    assert len(found) == 1

    measure = SimpleNamespace(name="closing")
    mixed = api["occurrences"](_query(
        [
            _item(classification="passthrough", inner_column="closing", raw_text="closing"),
            _item(classification="analytical", inner_column="closing", agg_function="sum", raw_text="SUM(closing)"),
        ],
        [measure],
    ))
    # The aggregated occurrence is not a second unaggregated column, and the
    # bare occurrence is not dropped because another item aggregates the name.
    assert len(mixed) == 1
    assert mixed[0][2] == "closing"
    assert mixed[0][3] is True and mixed[0][4] is False


def test_s3_04_requested_stat_is_stable_across_grain_and_inventory_order() -> None:
    api = _load()
    # max is stored first. A sum request must not read it.
    lookup = {
        ("revenue", "max"): _Col("revenue__max"),
        ("revenue", "sum"): _Col("revenue__sum"),
        ("revenue", "avg"): _Col("revenue__avg"),
        ("revenue", "count"): _Col("revenue__count"),
    }
    exact_sum = api["phys"]("revenue", "sum", lookup, True)
    coarse_sum = api["phys"]("revenue", "sum", lookup, False)
    exact_max = api["phys"]("revenue", "max", lookup, True)
    coarse_max = api["phys"]("revenue", "max", lookup, False)
    assert "revenue__sum" in exact_sum and "revenue__max" not in exact_sum
    assert "revenue__sum" in coarse_sum and coarse_sum.upper().startswith("SUM(")
    assert "revenue__max" in exact_max and "revenue__sum" not in exact_max
    assert "revenue__max" in coarse_max and coarse_max.upper().startswith("MAX(")
    exact_avg = api["phys"]("revenue", "avg", lookup, True)
    coarse_avg = api["phys"]("revenue", "avg", lookup, False)
    assert "revenue__avg" not in exact_avg
    assert "revenue__sum" in exact_avg and "revenue__count" in exact_avg
    assert "revenue__avg" not in coarse_avg
    assert api["phys"]("revenue", "min", lookup, True) == "NULL"
    assert api["phys"]("revenue", "min", lookup, False) == "NULL"


def test_s3_05_each_confirmed_repair_has_a_case_and_a_family_control() -> None:
    """The repairs pinned above, plus the family loop the package asks for."""
    api = _load()
    lookup = {
        ("revenue", "sum"): _Col("revenue__sum"),
        ("revenue", "min"): _Col("revenue__min"),
        ("revenue", "max"): _Col("revenue__max"),
    }
    for stat in ("sum", "min", "max"):
        exact = api["phys"]("revenue", stat, lookup, True)
        coarse = api["phys"]("revenue", stat, lookup, False)
        assert f"revenue__{stat}" in exact
        assert f"revenue__{stat}" in coarse
        assert coarse.upper().startswith(stat.upper() + "(")
    assert api["phys"]("revenue", "count_distinct", {("revenue", "count_distinct"): _Col("revenue__cd")}, False) == "NULL"
    for raw in ("ROUND(SUM(revenue), 2)", "CAST(SUM(revenue) AS NUMERIC)", "ABS(SUM(revenue))"):
        rendered = api["substitute"](raw, "revenue", '"revenue__sum"')
        assert "revenue__sum" in rendered
        assert "SUM(" not in rendered.upper()
