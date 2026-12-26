"""Bug-10457: a complex-SQL passthrough (window expression) keeps its value
lineage, taken from the binder's own containment walk; anything unprovable
stays None so AI disclosure fails closed."""
from __future__ import annotations

import types

import pytest

from src.api.routes import _ai_bound_source_columns, _complex_sql_source_column_ids
from src.semantic.binder import _validate_complex_sql_columns

VOCAB = {"channel_code", "net_sales", "salary"}


def _query(sql):
    return types.SimpleNamespace(raw_query=sql, input_dialect="postgres", model_id="m")


def _reads(sql):
    reads: set[str] = set()
    _validate_complex_sql_columns(_query(sql), types.SimpleNamespace(slug="m"), VOCAB, reads=reads)
    return reads


def test_the_containment_walk_records_what_a_window_query_reads():
    assert _reads(
        'SELECT "channel_code", SUM("net_sales") / NULLIF(SUM(SUM("net_sales")) OVER (), 0) AS "share" '
        'FROM "m" GROUP BY "channel_code"'
    ) == {"channel_code", "net_sales"}


@pytest.mark.parametrize("sql", [
    'SELECT * FROM "m"',
    'WITH q AS (SELECT * FROM "m") SELECT "salary" FROM q',
    'SELECT t.* FROM "m" t',
])
def test_star_reads_are_marked_unprovable(sql):
    assert "*" in _reads(sql)


def test_count_star_reads_no_column_value():
    assert _reads('SELECT "channel_code", COUNT(*) OVER () AS n FROM "m"') == {"channel_code"}


def _shape():
    measure = types.SimpleNamespace(name="net_sales", source_column_id="col-sales",
                                    user_defined_attribute_id=None, measure_type="standard")
    calc = types.SimpleNamespace(name="margin", measure_type="calculated", source_column_id=None)
    dim = types.SimpleNamespace(name="channel_code", source_column_id="col-channel",
                                user_defined_attribute_id=None)
    return types.SimpleNamespace(
        measures=[measure, calc], dimensions=[dim],
        columns_by_id={"col-sales": {"column_name": "net_sales"},
                       "col-channel": {"column_name": "channel_code"},
                       "col-salary": {"column_name": "salary"}},
    )


def _bound(reads, complex_sql=True):
    return types.SimpleNamespace(
        resolved_measures=[], resolved_dimensions=[], deployed_shape=_shape(),
        complex_sql_reads=reads, model=types.SimpleNamespace(id="model-1"),
        logical_query=types.SimpleNamespace(has_complex_sql=complex_sql),
    )


def test_complex_sql_lineage_maps_fields_and_physical_columns():
    assert _ai_bound_source_columns(_bound(frozenset({"net_sales", "channel_code", "salary"}))) == [
        {"model_id": "model-1", "column_id": c} for c in ("col-channel", "col-salary", "col-sales")
    ]


@pytest.mark.parametrize("reads", [None, frozenset(), frozenset({"unknown_col"}), frozenset({"margin"})])
def test_unprovable_complex_sql_lineage_stays_none(reads):
    assert _complex_sql_source_column_ids(_bound(reads)) is None
    assert _ai_bound_source_columns(_bound(reads)) is None


def test_non_complex_query_without_fields_is_unchanged():
    assert _ai_bound_source_columns(_bound(frozenset({"net_sales"}), complex_sql=False)) is None
