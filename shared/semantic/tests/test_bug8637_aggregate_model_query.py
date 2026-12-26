"""Regression proof for Bug-8637 aggregate-build/model-query identity."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from shared.semantic.aggregate_model_query import (
    compile_aggregate_model_query,
)
from shared.semantic.grain_resolver import (
    ResolvedAggregateLayout,
    ResolvedGrainCol,
    ResolvedMeasureCol,
)


@pytest.mark.asyncio
async def test_bug8637_build_sql_is_the_model_compile_join_closure(monkeypatch):
    """Test escape / Guard / Tier: T3.

    The returned build SQL must be byte-identical to the query-router model
    compile, including its join closure.  This fails against the pre-fix
    aggregate builder because no model-query compile exists on that path.
    """
    model_id = uuid4()
    expected_model_compile = (
        'SELECT "region" AS "region", SUM("amount") AS "amount__sum", '
        'COUNT(*) AS "__row_count__count" FROM "modely" '
        'JOIN "customers" ON "orders"."customer_id" = "customers"."id" '
        'GROUP BY "region"'
    )
    layout = ResolvedAggregateLayout(
        grain_cols=[
            ResolvedGrainCol(
                logical_name="region",
                dimension_id=uuid4(),
                source_table_id=uuid4(),
                source_column_name="region",
                physical_col_name="region",
            )
        ],
        measure_cols=[
            ResolvedMeasureCol(
                measure_id=uuid4(),
                measure_name="amount",
                stat_type="sum",
                aggregation_function="sum",
                source_table_id=uuid4(),
                source_column_name="amount",
                physical_col_name="amount__sum",
            )
        ],
    )

    async def fake_compile(model_id_arg, definition_sql, bearer_token):
        assert model_id_arg == model_id
        assert 'FROM "modely"' in definition_sql
        assert 'SELECT\n  "region",' in definition_sql
        assert 'GROUP BY "region"' in definition_sql
        assert bearer_token == "service-token"
        return {
            "rewritten_query": expected_model_compile,
            "materialization_source_schema": {"orders": {"amount": "NUMERIC(12, 2)"}},
        }

    monkeypatch.setattr(
        "shared.semantic.aggregate_model_query._compile_build_query",
        fake_compile,
    )
    monkeypatch.setattr(
        "shared.semantic.aggregate_model_query._mint_service_token",
        lambda tenant_id: "service-token" if tenant_id == "tenant-a" else "bad",
    )

    compiled = await compile_aggregate_model_query(
        db=SimpleNamespace(info={"tenant_id": "tenant-a"}),
        model_id=model_id,
        model_slug="modely",
        layout=layout,
        measures=[SimpleNamespace(id=layout.measure_cols[0].measure_id, name="amount")],
    )

    assert compiled.sql == expected_model_compile
    assert compiled.source_schema == {"orders": {"amount": "NUMERIC(12, 2)"}}
    assert compiled.output_columns == ("region", "amount__sum", "__row_count__count")


@pytest.mark.asyncio
@pytest.mark.parametrize("name,default_agg,node", [
    ("avg_base_amount", "avg", "Avg"),
    # Bug-17389: delimiter characters are part of a stored name, also for a declared percentile.
    ("[avg_base_amount]", "avg", "Avg"),
    ("[Revenue]", "p50", "WithinGroup"),
])
async def test_build_uses_selected_plain_measure_identity_inside_aggregate(monkeypatch, name, default_agg, node):
    """Test escape / Guard / Tier: T3.

    Bug-10518: plain semantic measures can share one physical column. The
    governed model compiler must bind the selected measure, then resolve its
    physical expression. The physical name alone is ambiguous in that model.
    """
    model_id = uuid4()
    measure_id = uuid4()
    layout = ResolvedAggregateLayout(
        grain_cols=[],
        measure_cols=[
            ResolvedMeasureCol(
                measure_id=measure_id,
                measure_name=name,
                stat_type=default_agg,
                aggregation_function=default_agg,
                source_table_id=uuid4(),
                source_column_name="base_amount",
                physical_col_name="avg_base_amount__avg",
            )
        ],
    )
    measure = SimpleNamespace(
        id=measure_id,
        name=name,
        measure_type="standard",
        default_agg=default_agg,
    )
    captured: dict[str, str] = {}

    async def fake_compile(_model_id, definition_sql, _bearer_token):
        captured["raw_query"] = definition_sql
        return {"rewritten_query": definition_sql}

    monkeypatch.setattr(
        "shared.semantic.aggregate_model_query._compile_build_query",
        fake_compile,
    )
    monkeypatch.setattr(
        "shared.semantic.aggregate_model_query._mint_service_token",
        lambda _tenant_id: "service-token",
    )

    compiled = await compile_aggregate_model_query(
        db=SimpleNamespace(info={"tenant_id": "tenant-a"}),
        model_id=model_id,
        model_slug="modely",
        layout=layout,
        measures=[measure],
    )

    import sqlglot
    from sqlglot import exp

    aggregate = sqlglot.parse_one(captured["raw_query"], read="postgres").find(getattr(exp, node))
    column = aggregate.find(exp.Column)
    assert column.name == name
    assert column.this.args.get("quoted") is True
    assert compiled.raw_query == captured["raw_query"]


@pytest.mark.parametrize("default_agg", ["sum", "avg"])
def test_optional_statistic_inventory_matches_generated_physical_columns(default_agg):
    """Bug-12471, Bug-13771: optional outputs apply only to included measures."""
    from shared.semantic.aggregate_model_query import build_aggregate_model_query, optional_measure_stat_types
    measure = SimpleNamespace(id=uuid4(), name="amount", default_agg=default_agg)
    excluded = SimpleNamespace(id=uuid4(), name="other_amount", default_agg="sum")
    column = ResolvedMeasureCol(
        measure_id=measure.id, measure_name="amount", stat_type="sum", aggregation_function="sum",
        source_table_id=uuid4(), source_column_name="amount", physical_col_name="amount__sum")
    _query, columns = build_aggregate_model_query(
        model_slug="sales", layout=ResolvedAggregateLayout(grain_cols=[], measure_cols=[column]),
        measures=[measure, excluded], include_quantiles=True, include_stats=True)
    physical = {name.split("amount__", 1)[1] for name in columns if name.startswith("amount__")}
    advertised = optional_measure_stat_types(measure)
    assert advertised <= physical
    assert "p50" in advertised and "p90" not in physical
    assert not any(name.startswith("other_amount__") for name in columns)


@pytest.mark.parametrize("default_agg", ["min", "max", "count"])
def test_numeric_companion_statistics_match_refresh_columns(default_agg):
    from shared.aggregate_stats import stat_columns_for_layout
    from shared.semantic.aggregate_model_query import build_aggregate_model_query
    from shared.semantic.grain_resolver import expand_additive_measure_specs

    measure = SimpleNamespace(id=uuid4(), name="amount", default_agg=default_agg)
    cols = [ResolvedMeasureCol(measure_id=measure.id, measure_name="amount", stat_type=stat,
        aggregation_function=stat, source_table_id=uuid4(), source_column_name="amount",
        physical_col_name=physical)
        for _, stat, physical in expand_additive_measure_specs("amount", default_agg, "numeric")]
    layout = ResolvedAggregateLayout(grain_cols=[], measure_cols=cols)
    _, output = build_aggregate_model_query(model_slug="sales", layout=layout, measures=[measure], include_stats=True)
    expected = {name for name, _ in stat_columns_for_layout(layout, lambda col: '"amount"')}
    assert expected and expected <= set(output)
    assert "amount__stddev_pop" in output


def test_long_measure_name_quantile_reads_its_statistic_not_its_shortened_name():
    """A name past the identifier limit is shortened with a hash, losing its
    ``__p50`` suffix; the percentile still comes from the statistic."""
    import sqlglot
    from sqlglot import exp

    from shared.semantic.aggregate_model_query import build_aggregate_model_query
    from shared.semantic.grain_resolver import bound_ident

    name = "m" * 60
    measure = SimpleNamespace(id=uuid4(), name=name, default_agg="sum")
    column = ResolvedMeasureCol(
        measure_id=measure.id, measure_name=name, stat_type="sum", aggregation_function="sum",
        source_table_id=uuid4(), source_column_name="amount", physical_col_name=bound_ident(f"{name}__sum"))
    query, columns = build_aggregate_model_query(
        model_slug="sales", layout=ResolvedAggregateLayout(grain_cols=[], measure_cols=[column]),
        measures=[measure], include_quantiles=True)

    alias = bound_ident(f"{name}__p50")
    assert not alias.endswith("__p50") and alias in columns
    [percentile] = [
        item.this for item in sqlglot.parse_one(query, read="postgres").expressions
        if item.alias == alias
    ]
    assert isinstance(percentile.this, exp.PercentileCont)
    assert float(percentile.this.this.name) == 0.5
