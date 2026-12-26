"""An ordered-set aggregate aggregates the measure it orders by (Bug-10878)."""
from types import SimpleNamespace

import pytest

from src.parsing.sql_parser import parse_sql_to_ir
from src.rewrite.calendar_support import _unaggregated_measure_occurrences


def _occurrences(sql):
    query = parse_sql_to_ir(sql, "00000000-0000-0000-0000-000000000001")
    bound = SimpleNamespace(
        logical_query=query, resolved_measures=[SimpleNamespace(name="value")],
    )
    return [(name, bare, has_aggregate) for _, _, name, bare, has_aggregate
            in _unaggregated_measure_occurrences(bound)]


@pytest.mark.parametrize("sql", [
    'SELECT PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY "value") AS "p50" FROM "m"',
    'SELECT SUM("value") AS "s", PERCENTILE_DISC(0.9) WITHIN GROUP (ORDER BY "value") AS "p90" FROM "m"',
])
def test_a_measure_ordered_inside_within_group_is_aggregated(sql):
    """The median of a measure is an aggregate of it, not a bare reference."""
    assert _occurrences(sql) == []


def test_a_measure_beside_an_aggregate_is_still_reported():
    assert _occurrences('SELECT "value" + SUM("value") AS "x" FROM "m"') == [("value", False, True)]
