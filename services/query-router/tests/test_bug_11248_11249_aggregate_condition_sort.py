"""Bug-11248 / Bug-11249 (external review MO round 3).

Bug-11248: a scalar-wrapped selection (``ABS(SUM(sales))``) is part of the
returned value; a compound sort referencing the measure name must rank by that
complete expression. The aggregate route can only rebuild the bare statistic,
so it declines and the source route answers. A PLAIN aggregate keeps the
Bug-11216 behavior; an explicitly-aliased selection makes the bare name read
the modeled default on every route (Bug-11251 alignment).

Bug-11249: a measure whose default aggregation is a percentile, named ONLY in
a bare condition/sort reference, is not in the binder's quantile inventory —
the coverage proof and dialect exactness gate never fire for it. The aggregate
route declines; the source route computes the percentile exactly.

Test escape: compound-sort tests selected plain aggregates only; bare
condition/sort references named plain-aggregated measures only.
Guard: the wrapped and percentile reference shapes decline to the source
route; the plain and aliased shapes keep their documented statistics.
Tier: T3 (wrong rows on the aggregate route).
"""
from __future__ import annotations

import pytest

from conftest import (
    make_agg_col,
    make_aggregate,
    make_bound_query,
    make_dimension,
    make_measure,
)
from src.parsing.sql_parser import parse_sql_to_ir
from src.rewrite.aggregate import AggregateRewriteUnsupported, rewrite_for_aggregate

pytestmark = pytest.mark.unit

_GRAIN = ["region"]


def test_explicit_null_order_is_preserved_as_explicit():
    from sqlglot import exp
    from src.rewrite.aggregate import _sort_key

    ordered = _sort_key(exp.column("region"), "DESC", True)
    assert ordered.sql(dialect="postgres") == "region DESC"
    assert ordered.meta.get("explicit_nulls") is True
    with pytest.raises(AggregateRewriteUnsupported, match="sort direction"):
        _sort_key(exp.column("region"), "SIDEWAYS", None)


def _rewrite(sql: str, *, shown: tuple[str, ...] = ("sales",)) -> str:
    measures = {
        "sales": make_measure("sales"),
        "latency": make_measure("latency", default_agg="p50"),
    }
    stored = [make_agg_col(measures["sales"], "sum"), make_agg_col(measures["sales"], "max")]
    if "latency" in sql:
        stored.append(make_agg_col(measures["latency"], "p50"))
    aggregate = make_aggregate(_GRAIN, stored)
    aggregate.grain_physical_cols = list(_GRAIN)
    bound = make_bound_query(
        [make_dimension(d) for d in _GRAIN], [measures[n] for n in shown],
        raw_sql=sql, grain=_GRAIN,
    )
    bound.logical_query = parse_sql_to_ir(sql, "model-1", protocol="jdbc")
    return rewrite_for_aggregate(bound, aggregate, "postgres")


class TestBug11248ScalarWrapperSort:
    def test_wrapped_selection_declines_to_source(self):
        # ABS(SUM(sales)) auto-aliases AS "sales"; ranking by the bare
        # statistic would pick a different Top-1 winner than the displayed
        # value (MO's witness: SUM=-100 shows 100 vs SUM=10 shows 10).
        with pytest.raises(AggregateRewriteUnsupported, match="scalar expression"):
            _rewrite(
                "SELECT region, ABS(SUM(sales)) FROM shop GROUP BY region "
                "ORDER BY COALESCE(sales, 0) DESC LIMIT 1"
            )

    def test_plain_aggregate_keeps_the_aggregate_route(self):
        rewritten = _rewrite(
            "SELECT region, MAX(sales) FROM shop GROUP BY region "
            "ORDER BY COALESCE(sales, 0) DESC LIMIT 1"
        )
        # Exact grain: the stored max column IS the group's maximum.
        assert 'COALESCE("sales__max", 0) DESC' in rewritten
        assert "LIMIT 1" in rewritten

    def test_explicit_alias_reads_the_modeled_default(self):
        # MAX(sales) AS mx: the name "sales" is NOT an output name — a bare
        # sort reference reads the modeled default (sum), matching the source
        # route, never the aliased expression's statistic.
        rewritten = _rewrite(
            "SELECT region, MAX(sales) AS mx FROM shop GROUP BY region "
            "ORDER BY COALESCE(sales, 0) DESC LIMIT 1"
        )
        order = rewritten.split("ORDER BY", 1)[1]
        assert 'COALESCE("sales__sum", 0) DESC' in order
        assert "sales__max" not in order


class TestBug11249BarePercentileReference:
    def test_unshown_p50_sort_declines_to_source(self):
        with pytest.raises(AggregateRewriteUnsupported, match="percentile"):
            _rewrite(
                "SELECT region, SUM(sales) AS total FROM shop GROUP BY region "
                "ORDER BY latency DESC LIMIT 1"
            )

    def test_unshown_p50_having_declines_to_source(self):
        with pytest.raises(AggregateRewriteUnsupported, match="percentile"):
            _rewrite(
                "SELECT region, SUM(sales) AS total FROM shop GROUP BY region "
                "HAVING latency > 50"
            )

    def test_unshown_p50_compound_sort_declines_to_source(self):
        with pytest.raises(AggregateRewriteUnsupported, match="percentile"):
            _rewrite(
                "SELECT region, SUM(sales) AS total FROM shop GROUP BY region "
                "ORDER BY COALESCE(latency, 0) DESC LIMIT 1"
            )


@pytest.mark.parametrize("sql, lossless", [
    # Position 2 is the fee; "fee" is also the output name of the third item.
    ("SELECT region, fee AS c, SUM(sales) AS fee FROM m GROUP BY region ORDER BY 2", True),
    ("SELECT region AS x, country AS region FROM m GROUP BY region, country ORDER BY 1", True),
    # No other item carries the name: the position reads as that field.
    ("SELECT region, fee AS c, SUM(sales) AS total FROM m GROUP BY region ORDER BY 2", False),
])
def test_a_sort_position_shared_with_another_items_output_name_keeps_the_written_order(sql, lossless):
    """Bug-11324: the name alone would point at the other item on any route."""
    parsed = parse_sql_to_ir(sql, "model-1")
    assert bool(getattr(parsed, "has_unresolvable_order", False)) is lossless
    assert (parsed.order_by == []) is lossless
