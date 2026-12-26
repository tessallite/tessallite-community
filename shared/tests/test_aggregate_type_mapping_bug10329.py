"""Bug-10329: an aggregate stores a measure as exactly as the source holds it."""
from __future__ import annotations

import pytest
import sqlglot

from shared.aggregate_type_mapping import aggregate_result_type as stored


@pytest.mark.parametrize("target", [
    "postgresql", "redshift", "snowflake", "bigquery", "sqlserver", "hadoop_spark", "databricks",
])
@pytest.mark.parametrize("source,source_type,kind", [
    ("postgresql", "TIMESTAMPTZ", "aware"),
    ("postgresql", "TIMESTAMP", "clock"),
    ("redshift", "TIMESTAMPTZ", "aware"),
    ("redshift", "TIMESTAMP", "clock"),
    ("snowflake", "TIMESTAMP_LTZ", "aware"),
    ("snowflake", "TIMESTAMPTZ", "aware"),
    ("snowflake", "TIMESTAMP_NTZ", "clock"),
    ("bigquery", "TIMESTAMP", "aware"),
    ("bigquery", "DATETIME", "clock"),
    ("sqlserver", "DATETIMEOFFSET", "aware"),
    ("sqlserver", "DATETIME2", "clock"),
    ("sqlserver", "SMALLDATETIME", "clock"),
    ("hadoop_spark", "TIMESTAMP", "aware"),
    ("hadoop_spark", "TIMESTAMP_NTZ", "clock"),
    ("databricks", "TIMESTAMP", "aware"),
    *[(source, type_name, type_name)
      for source in ("postgresql", "redshift", "snowflake", "bigquery", "sqlserver", "hadoop_spark", "databricks")
      for type_name in ("DATE", "TIME")],
])
def test_temporal_grain_keeps_source_kind_on_each_target(source, source_type, kind, target):
    """Bug-13429: a copied temporal grain retains its source zone meaning."""
    from shared.aggregate_type_mapping import grain_column_type, map_column_type

    expected = {
        "aware": {"postgresql": "TIMESTAMPTZ", "redshift": "TIMESTAMP WITH TIME ZONE",
                  "snowflake": "TIMESTAMPTZ(6)", "bigquery": "TIMESTAMP", "sqlserver": "DATETIMEOFFSET(6)",
                  "hadoop_spark": "TIMESTAMP", "databricks": "TIMESTAMP"},
        "clock": {"postgresql": "TIMESTAMP", "redshift": "TIMESTAMP", "snowflake": "TIMESTAMPNTZ(6)",
                  "bigquery": "DATETIME", "sqlserver": "DATETIME2(6)", "hadoop_spark": "TIMESTAMP_NTZ",
                  "databricks": "TIMESTAMP_NTZ"},
        "DATE": {target: "DATE"},
        "TIME": {"postgresql": "TIME", "redshift": "TIME", "snowflake": "TIME(6)", "bigquery": "TIME",
                 "sqlserver": "TIME(6)", "hadoop_spark": "TIMESTAMP", "databricks": "TIMESTAMP"},
    }[kind][target]
    # The existing same-connection path keeps its native spelling. SQLGlot's
    # Redshift renderer spells TIMESTAMPTZ as TIMESTAMP WITH TIME ZONE.
    if (source == target and target not in {"snowflake", "sqlserver"}) or {source, target} <= {"hadoop_spark", "databricks"}:
        expected = source_type
    elif source == target == "snowflake" and source_type == "TIMESTAMP_LTZ":
        expected = "TIMESTAMPLTZ(6)"
    elif source == target == "snowflake" and source_type == "TIMESTAMP_NTZ":
        expected = "TIMESTAMPNTZ(6)"
    elif source == target == "sqlserver" and source_type == "SMALLDATETIME":
        expected = "DATETIME2(0)"
    elif source == target == "sqlserver" and source_type == "DATETIME":
        expected = "DATETIME2(3)"
    elif source == target == "sqlserver" and source_type == "DATE":
        expected = "DATE"
    elif source == "sqlserver" and source_type == "SMALLDATETIME" and target == "snowflake":
        expected = "TIMESTAMPNTZ(0)"
    elif source in {"hadoop_spark", "databricks"} and source_type == "TIME" and target in {"snowflake", "sqlserver"}:
        expected = "TIME"
    assert map_column_type(source_type, source, target) == expected
    assert grain_column_type(target, source_type, source) == expected


@pytest.mark.parametrize("source,source_type,expected", [
    ("postgresql", "TIMESTAMP(6)",
     ("TIMESTAMP(6)", "TIMESTAMP", "TIMESTAMPNTZ(6)", "DATETIME", "DATETIME2(6)", "TIMESTAMP_NTZ", "TIMESTAMP_NTZ")),
    ("postgresql", "TIME(6)",
     ("TIME(6)", "TIME", "TIME(6)", "TIME", "TIME(6)", "TIMESTAMP", "TIMESTAMP")),
    ("snowflake", "TIMESTAMP_LTZ(9)",
     ("TIMESTAMPTZ", "TIMESTAMP WITH TIME ZONE", "TIMESTAMPLTZ(6)", "TIMESTAMP", "DATETIMEOFFSET(6)", "TIMESTAMP", "TIMESTAMP")),
    ("snowflake", "TIMESTAMP_NTZ(9)",
     ("TIMESTAMP", "TIMESTAMP", "TIMESTAMPNTZ(6)", "DATETIME", "DATETIME2(6)", "TIMESTAMP_NTZ", "TIMESTAMP_NTZ")),
    ("snowflake", "TIME(9)",
     ("TIME", "TIME", "TIME(6)", "TIME", "TIME(6)", "TIMESTAMP", "TIMESTAMP")),
    ("sqlserver", "DATETIMEOFFSET(7)",
     ("TIMESTAMPTZ", "TIMESTAMP WITH TIME ZONE", "TIMESTAMPTZ(6)", "TIMESTAMP", "DATETIMEOFFSET(6)", "TIMESTAMP", "TIMESTAMP")),
    ("sqlserver", "DATETIME2(7)",
     ("TIMESTAMP", "TIMESTAMP", "TIMESTAMPNTZ(6)", "DATETIME", "DATETIME2(6)", "TIMESTAMP_NTZ", "TIMESTAMP_NTZ")),
    ("sqlserver", "TIME(7)",
     ("TIME", "TIME", "TIME(6)", "TIME", "TIME(6)", "TIMESTAMP", "TIMESTAMP")),
])
def test_sized_temporal_grain_uses_microsecond_copy_precision(source, source_type, expected):
    """Bug-13429: a copied grain holds at most six fractional digits."""
    from shared.aggregate_type_mapping import map_column_type

    targets = ("postgresql", "redshift", "snowflake", "bigquery", "sqlserver", "hadoop_spark", "databricks")
    assert tuple(map_column_type(source_type, source, target) for target in targets) == expected


@pytest.mark.parametrize("source,source_type,target,expected", [
    ("snowflake", "TIMESTAMP_NTZ(9)", "snowflake", "TIMESTAMPNTZ(6)"),
    ("snowflake", "TIMESTAMP_TZ(9)", "sqlserver", "DATETIMEOFFSET(6)"),
    ("snowflake", "TIME(9)", "sqlserver", "TIME(6)"),
    ("sqlserver", "DATETIME2(7)", "snowflake", "TIMESTAMPNTZ(6)"),
    ("sqlserver", "DATETIMEOFFSET(7)", "postgresql", "TIMESTAMPTZ"),
    ("sqlserver", "TIME(7)", "sqlserver", "TIME(6)"),
    ("sqlserver", "DATETIME", "sqlserver", "DATETIME2(3)"),
    ("sqlserver", "SMALLDATETIME", "sqlserver", "DATETIME2(0)"),
])
def test_copied_temporal_grain_stores_at_microseconds_or_source_precision(
    source, source_type, target, expected,
):
    """Bug-13429: copies hold no more than six fractional digits."""
    from shared.aggregate_type_mapping import grain_column_type

    assert grain_column_type(target, source_type, source) == expected


@pytest.mark.parametrize("target,expected", [
    ("snowflake", "NUMBER(38, 2)"),
    ("redshift", "DECIMAL(38, 2)"),
    ("bigquery", "NUMERIC(31, 2)"),
    ("postgresql", "NUMERIC(38, 2)"),
    ("sqlserver", "DECIMAL(38, 2)"),
    ("hadoop_spark", "DECIMAL(38, 2)"),
])
def test_money_keeps_its_cents_on_every_target(target, expected):
    assert stored("sum", target, source_type="numeric(12,2)", source_dialect="postgresql") == expected
    assert stored("max", target, source_type="numeric(12,2)", source_dialect="postgresql") == expected


def test_floating_point_stays_floating_point_and_integers_stay_whole():
    assert stored("sum", "snowflake", source_type="FLOAT64", source_dialect="bigquery") == "FLOAT"
    assert stored("sum", "bigquery", source_type="double precision", source_dialect="postgresql") == "FLOAT64"
    assert stored("sum", "bigquery", source_type="INT64", source_dialect="bigquery") == "NUMERIC(29, 0)"
    assert stored("min", "redshift", source_type="integer", source_dialect="postgresql") == "BIGINT"


def test_bare_decimal_follows_the_source_dialect_default():
    # Snowflake NUMBER and Redshift DECIMAL hold no fraction; BigQuery NUMERIC holds 9.
    assert stored("sum", "postgresql", source_type="NUMBER", source_dialect="snowflake") == "NUMERIC(38, 0)"
    assert stored("sum", "postgresql", source_type="NUMERIC", source_dialect="bigquery") == "NUMERIC(38, 9)"
    assert stored("sum", "bigquery", source_type="BIGNUMERIC", source_dialect="bigquery") == "BIGNUMERIC(76, 38)"


@pytest.mark.asyncio
async def test_cross_database_layout_recovers_decimal_scale_from_its_source_table(monkeypatch):
    """A legacy bare measure retains its tenth decimal place when copied."""
    from types import SimpleNamespace
    from uuid import uuid4

    from shared import source_introspection
    from shared.semantic.grain_resolver import ResolvedMeasureCol
    from shared.semantic.numeric_scale import resolve_cross_database_measure_types

    orders, rates = uuid4(), uuid4()
    measure = ResolvedMeasureCol(
        measure_id=uuid4(), measure_name="rate", stat_type="sum", aggregation_function="sum",
        source_table_id=rates, source_column_name="rate", physical_col_name="rate__sum",
        source_data_type="numeric",
    )
    tables = [SimpleNamespace(id=orders, physical_name="sales.orders"),
              SimpleNamespace(id=rates, physical_name="finance.rates")]
    catalog = {
        "sales.orders": [{"column_name": "rate", "data_type": "numeric(18,2)"}],
        "finance.rates": [{"column_name": "rate", "data_type": "numeric(38,10)"}],
    }

    async def discover(_connection, table, **_kwargs):
        return catalog[table]

    monkeypatch.setattr(source_introspection, "discover_registered_table_columns", discover)
    connection = SimpleNamespace(connection_type="postgresql")
    [resolved] = await resolve_cross_database_measure_types([measure], tables, connection, tenant_session=None)
    target_type = stored("sum", "redshift", source_type=resolved.source_data_type, source_dialect="postgresql")
    assert target_type == "DECIMAL(38, 10)"


@pytest.mark.parametrize("target,expected", [
    ("redshift", "DECIMAL(38, 9)"),
    ("snowflake", "NUMBER(38, 9)"),
    ("bigquery", "NUMERIC(38, 9)"),
])
def test_bare_postgres_numeric_copy_uses_existing_exact_decimal_rule(target, expected):
    from shared.aggregate_type_mapping import map_column_type

    assert map_column_type("numeric", "postgresql", target) == expected
    assert map_column_type("DECIMAL", "postgresql", target) == expected
    assert map_column_type("numeric", "postgresql", "postgresql") == "numeric"


def test_unknown_source_type_is_stored_exactly_not_as_floating_point():
    assert stored("sum", "bigquery") == "NUMERIC(38, 9)"
    assert stored("sum", "hadoop_spark") == "DECIMAL(38, 9)"


def test_other_statistics_keep_their_fixed_types():
    assert stored("count", "snowflake", source_type="numeric(12,2)") == "NUMBER"
    assert stored("avg", "bigquery", source_type="numeric(12,2)") == "FLOAT64"


@pytest.mark.parametrize("dialect", ["snowflake", "redshift", "tsql", "databricks"])
def test_postgres_canonical_type_keeps_its_scale_when_translated(dialect):
    """The optimizer writes PostgreSQL-canonical column definitions and translates
    them to the target; a bare NUMERIC would become a whole-number type there."""
    sql = sqlglot.transpile(
        f"CREATE TABLE t (c {stored('sum', 'postgresql', source_type='numeric(12,2)')})",
        read="postgres", write=dialect,
    )[0]
    assert "(38, 2)" in sql


def _valid_on_bigquery(type_sql: str) -> bool:
    """BigQuery NUMERIC: precision - scale <= 29, scale <= 9; BIGNUMERIC: <= 38 / 38."""
    built = sqlglot.exp.DataType.build(type_sql, dialect="bigquery")
    params = [int(p.name) for p in built.expressions]
    precision, scale = params[0], params[1] if len(params) > 1 else 0
    if built.this == sqlglot.exp.DataType.Type.BIGDECIMAL:
        return scale <= 38 and precision - scale <= 38
    return scale <= 9 and precision - scale <= 29


@pytest.mark.parametrize("source_type,expected", [
    ("numeric(12,2)", "NUMERIC(31, 2)"),
    ("integer", "NUMERIC(29, 0)"),
    ("numeric(20,4)", "NUMERIC(33, 4)"),
    (None, "NUMERIC(38, 9)"),
    ("numeric(30,12)", "BIGNUMERIC(50, 12)"),
    ("numeric(38,20)", "BIGNUMERIC(58, 20)"),
    ("numeric(38,38)", "BIGNUMERIC(76, 38)"),
])
def test_postgres_canonical_type_is_valid_when_built_on_bigquery(source_type, expected):
    """Bug-10478/10479: cross-database builds write PostgreSQL-canonical types
    (NUMERIC(38, s)), which BigQuery rejects; the rendered CREATE and the recorded
    column list both carry the BigQuery type with its precision and scale."""
    from shared.semantic.materialization_plan import (
        MaterializationPlan, render_materialization_plan,
    )

    canonical = stored("sum", "postgresql", source_type=source_type, source_dialect="postgresql")
    rendered = render_materialization_plan(
        MaterializationPlan(
            drop_sql=None, create_sql=f"CREATE TABLE s.t (c {canonical})",
            select_sql="SELECT 1", column_defs=(("c", canonical),),
        ),
        target_connector="bigquery", source_connector="postgresql",
    )
    assert f"c {expected}" in rendered.statements[0]
    assert rendered.column_defs == (("c", expected),)
    assert _valid_on_bigquery(expected)
    # The BigQuery-native choice is the same type.
    assert stored("sum", "bigquery", source_type=source_type, source_dialect="postgresql") == expected


@pytest.mark.parametrize("target", ["snowflake", "redshift", "sqlserver", "hadoop_spark", "postgresql"])
def test_other_targets_keep_the_canonical_decimal(target):
    from shared.semantic.materialization_plan import (
        MaterializationPlan, render_materialization_plan,
    )

    rendered = render_materialization_plan(
        MaterializationPlan(
            drop_sql=None, create_sql="CREATE TABLE s.t (c NUMERIC(38, 2))",
            select_sql="SELECT 1", column_defs=(("c", "NUMERIC(38, 2)"),),
        ),
        target_connector=target, source_connector="postgresql",
    )
    assert "(38, 2)" in rendered.statements[0]
    assert "(38, 2)" in rendered.column_defs[0][1]


@pytest.mark.parametrize("source_dialect", ["postgresql", "snowflake"])
@pytest.mark.parametrize("source_type,scale", [("NUMERIC(18,4)", 4), ("NUMERIC(30,12)", 12)])
def test_decimal_grain_type_preserves_its_declared_scale(source_dialect, source_type, scale):
    from decimal import Decimal
    from shared.aggregate_type_mapping import grain_column_type, map_column_type

    target = map_column_type(source_type, source_dialect, "bigquery")
    assert grain_column_type("bigquery", source_type, source_dialect) == target
    built = sqlglot.exp.DataType.build(target, dialect="bigquery")
    assert int(built.expressions[1].name) == scale
    assert _valid_on_bigquery(target)
    if scale > 9:
        assert built.this == sqlglot.exp.DataType.Type.BIGDECIMAL
        # These distinct grain keys must never be rounded to NUMERIC's scale9.
        first, second = Decimal("1.000000000001"), Decimal("1.000000000002")
        quantum = Decimal(1).scaleb(-int(built.expressions[1].name))
        assert first.quantize(quantum) != second.quantize(quantum)


def test_unrepresentable_decimal_grain_refuses_instead_of_rounding_keys():
    from shared.aggregate_type_mapping import grain_column_type

    with pytest.raises(ValueError, match="cannot preserve"):
        grain_column_type("bigquery", "NUMERIC(76,40)", "postgresql")


def test_bigquery_integer_grain_keeps_its_64_bit_range_on_postgresql():
    from shared.aggregate_type_mapping import grain_column_type

    assert grain_column_type("postgresql", "INTEGER", "bigquery") == "BIGINT"


@pytest.mark.parametrize("source,source_dialect,target,kind", [
    ("integer", "postgresql", "bigquery", sqlglot.exp.DataType.Type.BIGINT),
    ("STRING", "bigquery", "postgresql", sqlglot.exp.DataType.Type.TEXT),
])
def test_nonnumeric_grain_type_keeps_its_target_family(source, source_dialect, target, kind):
    from shared.aggregate_type_mapping import map_column_type

    dialect = "postgres" if target == "postgresql" else target
    assert sqlglot.exp.DataType.build(map_column_type(source, source_dialect, target), dialect=dialect).this == kind


def test_native_bigquery_decimal_keeps_its_whole_and_fractional_range_on_postgres():
    from shared.aggregate_type_mapping import grain_column_type, numeric_column_shape

    declared = grain_column_type("postgresql", "BIGNUMERIC(76,38)", "bigquery")
    assert numeric_column_shape(declared, "postgresql") == numeric_column_shape("NUMERIC(76,38)", "postgresql")
    types = [grain_column_type("postgresql", "BIGNUMERIC", "bigquery")]
    types.extend(stored(stat, "postgresql", source_type="BIGNUMERIC", source_dialect="bigquery")
                 for stat in ("sum", "min", "max"))
    for declaration in types:
        shape = numeric_column_shape(declaration, "postgresql")
        assert shape.scale == 38 and shape.precision - shape.scale >= 39


@pytest.mark.parametrize("target,dialect", [
    ("redshift", "redshift"), ("snowflake", "snowflake"),
    ("sqlserver", "tsql"), ("hadoop_spark", "spark"), ("bigquery", "bigquery"),
])
def test_wide_sum_fits_both_physical_ddl_and_load_metadata(target, dialect):
    from shared.aggregate_type_mapping import numeric_column_shape
    from shared.semantic.materialization_plan import MaterializationPlan, render_materialization_plan

    canonical = stored("sum", "postgresql", source_type="NUMERIC(38,30)", source_dialect="postgresql")
    assert numeric_column_shape(canonical, "postgresql").precision > 38
    plan = render_materialization_plan(
        MaterializationPlan(None, f"CREATE TABLE s.t (c {canonical})", column_defs=(("c", canonical),)),
        target_connector=target,
    )
    ddl = sqlglot.parse_one(plan.statements[0], read=dialect).find(sqlglot.exp.ColumnDef)
    physical = numeric_column_shape(ddl.args["kind"].sql(dialect=dialect), dialect)
    assert physical == numeric_column_shape(plan.column_defs[0][1], dialect)
    assert physical.scale == 30
    assert 8 <= physical.precision - physical.scale <= (38 if dialect == "bigquery" else 8)


def test_sum_beyond_postgres_declared_precision_uses_consistent_load_type():
    from shared.semantic.materialization_plan import MaterializationPlan, render_materialization_plan

    canonical = stored("sum", "postgresql", source_type="NUMERIC(1000,9)", source_dialect="postgresql")
    assert not sqlglot.exp.DataType.build(canonical, dialect="postgres").expressions
    plan = render_materialization_plan(
        MaterializationPlan(None, f"CREATE TABLE s.t (c {canonical})", column_defs=(("c", canonical),)),
        target_connector="redshift",
    )
    ddl = sqlglot.parse_one(plan.statements[0], read="redshift").find(sqlglot.exp.ColumnDef)
    assert ddl.args["kind"] == sqlglot.exp.DataType.build(plan.column_defs[0][1], dialect="redshift")
