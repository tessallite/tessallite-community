"""Constitution 4.17: artifacts on another connection answer only with matching behaviour.

An aggregate or pocket on a different connection from its source may answer a
query that filters, groups or sorts on text only when both connections' measured
behaviour profiles agree on text. Otherwise the source answers, with the reason.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import MappingProxyType, SimpleNamespace

import pytest
from result_fakes import empty_metadata_session

from shared.artifact_version_gate import FUNCTION_SEMANTICS_VERSION
from shared.connection_behaviour import (
    ARITHMETIC, ARITHMETIC_PROBE_VERSION, AVERAGE, AVERAGE_PROBE_VERSION,
    PROFILE_CONFIG_KEY, PROFILE_VERSION,
)
from shared.db.models import DataSource, DataTarget, ProjectConnection
from shared.artifact_target_binding import record_current_function_semantics
from src.parsing.sql_parser import parse_sql_to_ir
from src.routing.cross_connection_parity import parity_refusal, text_fields_used

pytestmark = pytest.mark.real_connection_parity

@pytest.fixture(autouse=True)
def _empty_system_settings(monkeypatch):
    async def system_db():
        yield empty_metadata_session()

    monkeypatch.setattr("shared.db.session.get_system_db", system_db)


TABLE_ID = uuid.uuid4()
DATA_SOURCE_ID = uuid.uuid4()
SOURCE_ID = uuid.uuid4()
TARGET_CONN_ID = uuid.uuid4()
TARGET_ID = uuid.uuid4()

CASE_SENSITIVE = {
    "case_eq": "0", "accent_eq": "0", "trailing_space_eq": "0", "like_case": "0",
    "text_order": "[10, 9, a, A, a b, ab, b, B, e, é, _x]", "text_groups": "4",
    "null_order_asc": "[1, 2, null]", "null_order_desc": "[2, 1, null]", "empty_is_null": "0",
    "int_division": "-3.5", "decimal_to_int": "-3", "float_to_int": "-2",
    "int_sum_overflow": "2147483648",
    "bigint_sum_overflow": "9223372036854775808", "bigint_sum_underflow": "-9223372036854775809",
    "round_decimal_half": "-3", "round_float_half": "-2",
}
CASE_INSENSITIVE = {**CASE_SENSITIVE, "case_eq": "1", "like_case": "1", "text_groups": "2"}


def _conn(conn_id, results=None):
    config = {} if results is None else {
        PROFILE_CONFIG_KEY: {
            "version": PROFILE_VERSION, "results": results,
            "family_versions": {
                AVERAGE: AVERAGE_PROBE_VERSION, ARITHMETIC: ARITHMETIC_PROBE_VERSION,
            },
        },
    }
    return SimpleNamespace(id=conn_id, config=config, connection_type="postgresql")


class _Db:
    def __init__(self, target_conn, collations=None):
        self._rows = {
            (DataTarget, TARGET_ID): SimpleNamespace(project_connection_id=target_conn.id),
            (ProjectConnection, target_conn.id): target_conn,
        }
        self._collations = collations or {}

    async def get(self, cls, key):
        return self._rows.get((cls, key))

    async def execute(self, _stmt):
        if _stmt.column_descriptions[0].get("entity") is DataSource:
            return SimpleNamespace(scalar_one_or_none=lambda: SOURCE_ID)
        rows = [(COLUMN_IDS[name], c) for name, c in self._collations.items()]
        columns = [SimpleNamespace(id=column_id, model_table_id=TABLE_ID, column_name=name, source_collation=collation, data_type="text") for (column_id, collation), name in zip(rows, self._collations)]
        return SimpleNamespace(all=lambda: rows, scalars=lambda: SimpleNamespace(all=lambda: columns))


COLUMN_IDS = {"region": uuid.uuid4(), "country": uuid.uuid4()}


def _bound(dims=(), filters=(), order_by=(), types=None):
    objs = {
        d: SimpleNamespace(name=d, source_column_id=COLUMN_IDS.get(d), user_defined_attribute_id=None)
        for d in dims
    }
    return SimpleNamespace(
        model=SimpleNamespace(id=uuid.uuid4(), deployed_version_id=None),
        resolved_dimensions=list(objs.values()),
        resolved_filters=[SimpleNamespace(dimension_name=f) for f in filters],
        where_referenced_dimensions=set(),
        resolved_dimensions_by_name=objs,
        dim_type_by_name=types or {},
        logical_query=SimpleNamespace(order_by=list(order_by)),
        resolved_measures=[],
    )


def _artifact():
    artifact = SimpleNamespace(model_id=uuid.uuid4(), target_id=TARGET_ID, built_for_storage_binding={})
    record_current_function_semantics(artifact)
    return artifact


@pytest.fixture
def source_is(monkeypatch):
    def _set(conn):
        async def _resolve(model_id, db):
            if conn is None:
                raise ValueError("no single source connection")
            return conn
        monkeypatch.setattr("shared.aggregate_connection.resolve_source_connection", _resolve)
        from src.rewrite import snapshot_graph_resolvers
        original = snapshot_graph_resolvers.resolve_all_tables
        async def tables(model, db, *, deployed_shape=None):
            if getattr(model, "deployed_version_id", None):
                return await original(model, db, deployed_shape=deployed_shape)
            return [SimpleNamespace(id=TABLE_ID, source_id=DATA_SOURCE_ID, physical_name="public.sales")]
        async def discover(*args, **kwargs):
            return {name: "__database_default__" for name in ("region", "country", "qty")}
        monkeypatch.setattr(snapshot_graph_resolvers, "resolve_all_tables", tables)
        monkeypatch.setattr("shared.source_introspection.discover_column_collations", discover)
    return _set


@pytest.mark.parametrize("redshift_side", ["source", "target", "both", "neither"])
@pytest.mark.parametrize("use", ["text", "ratio", "safe_div", "round", "integer_cast", "date_cast"])
async def test_a_redshift_boundary_is_not_proven_by_checks_without_a_table(source_is, use, redshift_side):
    """Bug-19707: agreeing checks do not cover stored text and numbers of Redshift."""
    source, target = _conn(SOURCE_ID, CASE_SENSITIVE), _conn(TARGET_CONN_ID, CASE_SENSITIVE)
    if redshift_side in ("source", "both"):
        source.connection_type = "redshift"
    if redshift_side in ("target", "both"):
        target.connection_type = "redshift"
    for conn in (source, target):
        if conn.connection_type == "redshift":
            conn.config[PROFILE_CONFIG_KEY]["family_versions"] = {AVERAGE: 9, ARITHMETIC: ARITHMETIC_PROBE_VERSION}
    source_is(source)
    bound = _bound(dims=("region",) if use == "text" else (), types={"region": "text"})
    expression = {"ratio": "SUM(a) / SUM(b)", "safe_div": "safe_div(SUM(a), SUM(b))", "round": "ROUND(SUM(a))",
                  "integer_cast": "CAST(SUM(a) AS INTEGER)", "date_cast": "CAST(day AS DATE)"}.get(use)
    if expression:
        bound.logical_query = parse_sql_to_ir(f"SELECT {expression} FROM sales", str(bound.model.id))

    reason = await parity_refusal(bound, _artifact(), _Db(target, {"region": "__database_default__"}), artifact_kind="aggregate")

    assert (reason is not None) == (redshift_side in ("source", "target") and use != "date_cast"), reason


@pytest.mark.parametrize("expression, refused", [("log(1000)", True), ("ln(1000)", False), ("div(7, 2)", True)])
@pytest.mark.parametrize("on_source", [False, True])
async def test_unproven_materialized_mathematical_expression_uses_source(source_is, expression, refused, on_source):
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = "bigquery"
    source_is(source)
    target = _conn(TARGET_CONN_ID, CASE_SENSITIVE)
    target.connection_type = "postgresql"
    bound = _bound()
    bound.logical_query.raw_query = f"SELECT {expression} FROM sales"

    verdict = await parity_refusal(bound, _artifact(), _Db(source if on_source else target))
    if refused:
        assert "preserve the source answer" in verdict
    else:
        assert verdict is None


@pytest.mark.parametrize("connection_type", ["bigquery", "redshift", "hadoop_spark", "sqlserver"])
@pytest.mark.parametrize("kind", ["aggregate", "pocket"])
@pytest.mark.parametrize("same_connection", [True, False])
async def test_stored_rows_require_current_function_semantics(source_is, connection_type, kind, same_connection):
    connection = _conn(SOURCE_ID, CASE_SENSITIVE)
    connection.connection_type = connection_type
    source_is(connection)
    target = connection if same_connection else _conn(TARGET_CONN_ID, CASE_SENSITIVE)
    if not same_connection:
        target.connection_type = "postgresql"
    bound = _bound()
    # A stored value or filter can use a changed function even when none
    # appears in the query asking to read the materialization.
    bound.logical_query.raw_query = "SELECT COUNT(*) FROM sales"
    artifact = _artifact()
    artifact.built_for_storage_binding = {}
    assert "full rebuild" in await parity_refusal(bound, artifact, _Db(target), artifact_kind=kind)
    artifact.built_for_storage_binding = {"function_semantics_version": FUNCTION_SEMANTICS_VERSION - 1}
    assert "full rebuild" in await parity_refusal(bound, artifact, _Db(target), artifact_kind=kind)
    record_current_function_semantics(artifact)
    assert await parity_refusal(bound, artifact, _Db(target), artifact_kind=kind) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("source_type,stored_type,source_dialect,target_dialect,refused", [
    ("INTEGER", "BIGINT", "postgresql", "snowflake", False),
    ("NUMERIC(18,2)", "DECIMAL(20,2)", "postgresql", "postgresql", True),
    ("NUMERIC(18,2)", "DECIMAL(18,1)", "postgresql", "postgresql", True),
    ("FLOAT", "FLOAT", "hadoop_spark", "hadoop_spark", True),
    ("FLOAT", "DOUBLE", "hadoop_spark", "hadoop_spark", True),
    ("REAL", "FLOAT(53)", "sqlserver", "sqlserver", True),
])
async def test_numeric_security_pocket_uses_stored_type_parity(
    source_is, monkeypatch, source_type, stored_type, source_dialect, target_dialect, refused,
):
    from unittest.mock import AsyncMock

    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = source_dialect
    target = _conn(TARGET_CONN_ID, CASE_SENSITIVE)
    target.connection_type = target_dialect
    source_is(source)
    monkeypatch.setattr(
        "src.routing.cross_connection_parity._security_fields",
        AsyncMock(return_value={"secured": SimpleNamespace(data_type=source_type)}),
    )
    artifact = _artifact()
    artifact.row_manifest = {"columns": [
        {"logical_name": "secured", "physical_column": "secured", "output_type": stored_type},
    ]}
    security = SimpleNamespace(
        security_dimension_bindings=(("secured", "secured", "public.sales"),),
        security_dimension_columns=("secured",),
    )
    reason = await parity_refusal(
        _bound(dims=["year"], types={"year": "INTEGER"}), artifact, _Db(target),
        artifact_kind="pocket", security=security,
    )
    assert (reason is not None) is refused
    if refused:
        assert "secured" not in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_type,refused", [
    ("DECIMAL(20,2)", True), ("DECIMAL(18,1)", True),
])
async def test_numeric_security_aggregate_reads_actual_target_type(
    source_is, monkeypatch, stored_type, refused,
):
    from unittest.mock import AsyncMock

    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = "postgresql"
    target = _conn(TARGET_CONN_ID, CASE_SENSITIVE)
    target.connection_type = "postgresql"
    source_is(source)
    column_id = str(uuid.uuid4())
    monkeypatch.setattr(
        "src.routing.cross_connection_parity._security_fields",
        AsyncMock(return_value={"secured": SimpleNamespace(data_type="NUMERIC(18,2)")}),
    )
    discover = AsyncMock(return_value=[{"column_name": "stored_amount", "data_type": stored_type}])
    monkeypatch.setattr("shared.source_introspection.discover_columns", discover)
    artifact = _artifact()
    artifact.physical_table_name = "public.cached_sales"
    artifact.grain_keys = (MappingProxyType({"input_column_ids": (column_id,), "physical_column": "stored_amount"}),)
    security = SimpleNamespace(
        security_dimension_bindings=(("secured", "amount", "public.sales"),),
        security_dimension_column_ids=(("secured", column_id),),
        security_dimension_columns=("amount",),
    )
    reason = await parity_refusal(
        _bound(dims=["year"], types={"year": "INTEGER"}), artifact, _Db(target),
        security=security,
    )
    assert (reason is not None) is refused
    from src.api._sql_disclosure import consumer_route_reason

    public = consumer_route_reason("source", reason, ["active_rule"])
    assert "row-security column types" in public
    assert "secured" not in public and "stored_amount" not in public
    discover.assert_awaited_once()
    assert discover.await_args.kwargs["schema"] == "public"
    assert discover.await_args.kwargs["table"] == "cached_sales"


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_type,refused", [("integer", True), ("bigint", False)])
async def test_bigquery_whole_number_security_requires_full_target_range(
    source_is, monkeypatch, stored_type, refused,
):
    from unittest.mock import AsyncMock

    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = "bigquery"
    target = _conn(TARGET_CONN_ID, CASE_SENSITIVE)
    target.connection_type = "postgresql"
    source_is(source)
    column_id = str(uuid.uuid4())
    monkeypatch.setattr(
        "src.routing.cross_connection_parity._security_fields",
        AsyncMock(return_value={"secured": SimpleNamespace(data_type="INTEGER")}),
    )
    monkeypatch.setattr(
        "shared.source_introspection.discover_columns",
        AsyncMock(return_value=[{"column_name": "stored_key", "data_type": stored_type}]),
    )
    artifact = _artifact()
    artifact.physical_table_name = "public.cached_sales"
    artifact.grain_keys = (MappingProxyType({"input_column_ids": (column_id,), "physical_column": "stored_key"}),)
    security = SimpleNamespace(
        security_dimension_bindings=(("secured", "key", "public.sales"),),
        security_dimension_column_ids=(("secured", column_id),),
        security_dimension_columns=("key",),
    )

    reason = await parity_refusal(
        _bound(dims=["year"], types={"year": "INTEGER"}), artifact, _Db(target),
        security=security,
    )

    assert (reason is not None) is refused


@pytest.mark.asyncio
@pytest.mark.parametrize("source_type,source_kind,stored_kind,stored_type,refused", [
    ("sqlserver", "int", "postgresql", "integer", False),
    ("bigquery", "INTEGER", "postgresql", "bigint", False),
    ("sqlserver", "tinyint", "sqlserver", "tinyint", False),
    ("sqlserver", "tinyint", "sqlserver", "smallint", False),
    ("hadoop_spark", "tinyint", "sqlserver", "tinyint", True),
    ("sqlserver", "smallint", "sqlserver", "tinyint", True),
    ("sqlserver", "tinyint", "postgresql", "mystery_int", True),
])
async def test_whole_number_security_compares_value_ranges_not_bit_widths(
    source_is, monkeypatch, source_type, source_kind, stored_kind, stored_type, refused,
):
    """SQL Server TINYINT is unsigned (0..255), Spark TINYINT signed (-128..127)."""
    from unittest.mock import AsyncMock

    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = source_type
    target = _conn(TARGET_CONN_ID, CASE_SENSITIVE)
    target.connection_type = stored_kind
    source_is(source)
    column_id = str(uuid.uuid4())
    monkeypatch.setattr(
        "src.routing.cross_connection_parity._security_fields",
        AsyncMock(return_value={"secured": SimpleNamespace(data_type=source_kind)}),
    )
    monkeypatch.setattr(
        "shared.source_introspection.discover_columns",
        AsyncMock(return_value=[{"column_name": "stored_key", "data_type": stored_type}]),
    )
    artifact = _artifact()
    artifact.physical_table_name = "dbo.cached_sales"
    artifact.grain_keys = (MappingProxyType({"input_column_ids": (column_id,), "physical_column": "stored_key"}),)
    security = SimpleNamespace(
        security_dimension_bindings=(("secured", "key", "dbo.sales"),),
        security_dimension_column_ids=(("secured", column_id),),
        security_dimension_columns=("key",),
    )

    reason = await parity_refusal(
        _bound(dims=["year"], types={"year": "INTEGER"}), artifact, _Db(target),
        security=security,
    )

    assert (reason is not None) is refused


@pytest.mark.asyncio
async def test_a_text_query_on_a_connection_that_ignores_case_goes_to_source(source_is):
    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))
    bound = _bound(dims=["region"], types={"region": "VARCHAR"})

    reason = await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_INSENSITIVE)))

    assert reason is not None and "text" in reason and "region" in reason and "4.17" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("catalogue,admitted", [
    ({"region": "__database_default__"}, True),
    ({"region": "explicit_collation"}, False),
    ({}, False),
])
async def test_live_routes_admit_text_columns_only_with_the_source_default_collation(source_is, monkeypatch, catalogue, admitted):
    # The optimizer proof half of this test went with the proof (Bug-17545, owner
    # question 2); the live route keeps the same collation evidence.
    from unittest.mock import AsyncMock

    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))
    discover = AsyncMock(return_value=catalogue)
    monkeypatch.setattr("shared.source_introspection.discover_column_collations", discover)
    bound = _bound(dims=["region"], types={"region": "text"})
    db = _Db(_conn(TARGET_CONN_ID, dict(CASE_SENSITIVE)), {"region": "__database_default__"})

    refusal = await parity_refusal(bound, _artifact(), db)
    assert (refusal is None) is admitted


@pytest.mark.asyncio
async def test_a_column_with_its_own_collation_goes_to_source_even_when_profiles_match(source_is):
    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))

    reason = await parity_refusal(
        _bound(dims=["region"], types={"region": "nvarchar"}),
        _artifact(),
        _Db(_conn(TARGET_CONN_ID, dict(CASE_SENSITIVE)), {"region": "Latin1_General_CI_AI"}),
    )

    assert reason is not None and "own column collation" in reason and "region" in reason
    from src.api._sql_disclosure import consumer_route_reason

    public = consumer_route_reason("source", reason, [])
    assert "text column collation" in public
    assert "region" not in public and "Latin1_General_CI_AI" not in public


@pytest.mark.asyncio
@pytest.mark.parametrize("connector,catalog,table_name,own_collation", [
    ("bigquery", "tessallite-io", "sales", "und:ci"),
    ("snowflake", "SOURCE_DB", '"sales"', "en-ci"),
])
@pytest.mark.parametrize("collation,refused", [
    ("__database_default__", False),
    ("own", True),
    ("__unknown__", True),
])
async def test_qualified_source_table_certifies_its_actual_namespace(
    source_is, monkeypatch, connector, catalog, table_name, own_collation, collation, refused,
):
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = connector
    source.project_id = uuid.uuid4()
    source_is(source)
    table = SimpleNamespace(
        id=TABLE_ID, source_id=DATA_SOURCE_ID,
        physical_name=f"{catalog}.dataset.{table_name}",
    )

    async def tables(*_args, **_kwargs):
        return [table]

    source_catalogues = {
        (catalog, "dataset", table_name): {"region": "__database_default__"},
        (None, "dataset", table_name): {"region": own_collation},
    }

    async def discover(_source, *, catalog, schema, table, tenant_session):
        return source_catalogues.get((catalog, schema, table), {})

    monkeypatch.setattr("src.rewrite.snapshot_graph_resolvers.resolve_all_tables", tables)
    monkeypatch.setattr("shared.source_introspection.discover_column_collations", discover)
    stored_collation = own_collation if collation == "own" else collation
    reason = await parity_refusal(
        _bound(dims=["region"], types={"region": "text"}), _artifact(),
        _Db(_conn(TARGET_CONN_ID, dict(CASE_SENSITIVE)), {"region": stored_collation}),
    )
    assert (reason is not None) is refused
    if refused:
        assert "own column collation" in reason


@pytest.mark.asyncio
async def test_a_text_field_that_resolves_to_no_column_is_not_covered(source_is):
    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))

    reason = await parity_refusal(
        _bound(dims=["mystery"], types={"mystery": "text"}),
        _artifact(), _Db(_conn(TARGET_CONN_ID, dict(CASE_SENSITIVE))),
    )

    assert reason is not None and "mystery" in reason


@pytest.mark.asyncio
async def test_a_connection_never_measured_is_never_alike(source_is):
    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))

    assert await parity_refusal(
        _bound(dims=["region"], types={"region": "text"}),
        _artifact(), _Db(_conn(TARGET_CONN_ID)),
    ) is not None


@pytest.mark.asyncio
async def test_same_connection_always_answers_text(source_is):
    shared_conn = _conn(TARGET_CONN_ID)
    source_is(shared_conn)

    assert await parity_refusal(
        _bound(dims=["region"], types={"region": "text"}), _artifact(), _Db(shared_conn),
    ) is None


@pytest.mark.asyncio
async def test_numeric_date_and_boolean_fields_are_not_affected(source_is):
    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))
    bound = _bound(
        dims=["year", "order_date", "is_open"],
        filters=["year"],
        types={"year": "INT64", "order_date": "DATE", "is_open": "BOOLEAN"},
    )

    assert await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_INSENSITIVE))) is None


@pytest.mark.parametrize("bound, expected", [
    (_bound(filters=["region"], types={"region": "string"}), ["region"]),
    (_bound(dims=["region"], order_by=[("region", "asc")], types={"region": "STRING"}), ["region"]),
    (_bound(dims=["mystery"]), ["mystery"]),
    (_bound(dims=["year"], types={"year": "bigint"}), []),
])
def test_text_fields_cover_filters_sorts_and_untyped_fields(bound, expected):
    assert text_fields_used(bound) == expected


def test_bare_measure_dimensions_use_deployed_numeric_column_types():
    bound = _bound()
    float_id, decimal_id = uuid.uuid4(), uuid.uuid4()
    bound.resolved_dimensions = [
        SimpleNamespace(name="copy_float", source_column_id=float_id),
        SimpleNamespace(name="copy_scaled_decimal", source_column_id=decimal_id),
    ]
    bound.deployed_shape = SimpleNamespace(columns_by_id={
        str(float_id): {"data_type": "double precision"},
        str(decimal_id): {"data_type": "numeric(18,4)"},
    })
    assert text_fields_used(bound) == []
    bound.deployed_shape.columns_by_id.pop(str(float_id))
    assert text_fields_used(bound) == ["copy_float"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["where", "order", "group"])
async def test_cross_connection_float_comparisons_use_source(source_is, operation):
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = "bigquery"
    source_is(source)
    bound = _bound(dims=["copy_float"])
    float_id = uuid.uuid4()
    bound.resolved_dimensions = [SimpleNamespace(name="copy_float", source_column_id=float_id)]
    bound.deployed_shape = SimpleNamespace(columns_by_id={
        str(float_id): {"data_type": "FLOAT64"},
    })
    if operation == "where":
        bound.resolved_filters = [SimpleNamespace(dimension_name="copy_float")]
    elif operation == "order":
        bound.logical_query.order_by = [("copy_float", "asc")]
    else:
        bound.logical_query.grain = ["copy_float"]

    reason = await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE)))
    assert reason is not None and "floating-point comparison behaviour" in reason


@pytest.mark.asyncio
async def test_filter_only_float_uses_pinned_type_and_is_refused(source_is):
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = "postgresql"
    source_is(source)
    bound = _bound(filters=["copy_float"])
    float_id = uuid.uuid4()
    bound.resolved_filter_dimensions_by_name = {
        "copy_float": SimpleNamespace(name="copy_float", source_column_id=float_id),
    }
    bound.deployed_shape = SimpleNamespace(columns_by_id={
        str(float_id): {"data_type": "double precision"},
    })

    reason = await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE)))
    assert reason is not None and "floating-point comparison behaviour" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("comparison", ["having", "measure_filter", "order_alias", "group_case"])
async def test_all_bound_float_comparisons_use_source(source_is, comparison):
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = "postgresql"
    source_is(source)
    bound = _bound(dims=["region"], types={"region": "text"})
    score_id = uuid.uuid4()
    score = SimpleNamespace(name="score", source_column_id=score_id)
    bound.resolved_measures = [score]
    bound.resolved_measures_by_name = {"score": score}
    bound.deployed_shape = SimpleNamespace(columns_by_id={
        str(score_id): {"data_type": "double precision"},
    })
    if comparison == "having":
        bound.logical_query.having_columns = ["SCORE"]
        bound.logical_query.raw_query = "SELECT region, MAX(score) FROM sales GROUP BY region HAVING MAX(score) > 10"
    elif comparison == "measure_filter":
        bound.resolved_measure_filters = [SimpleNamespace(measure_name="score", measure=score)]
    elif comparison == "order_alias":
        bound.logical_query.order_by = [("TOP_SCORE", "desc")]
        bound.logical_query.select_expressions = [SimpleNamespace(
            alias="top_score", inner_column="score", raw_text="MAX(score)",
        )]
    else:
        bound.resolved_measures = []
        bound.resolved_measures_by_name = {}
        bound.resolved_dimensions.append(score)
        bound.resolved_dimensions_by_name["score"] = score
        bound.logical_query.grain = ["SCORE"]

    reason = await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE)))
    assert reason is not None and "floating-point comparison behaviour" in reason


@pytest.mark.asyncio
async def test_ordered_case_alias_checks_every_parsed_input(source_is):
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = "postgresql"
    source_is(source)
    bound = _bound(
        dims=["order_id", "flag", "score"],
        types={"order_id": "integer", "flag": "boolean", "score": "double precision"},
    )
    bound.logical_query = parse_sql_to_ir(
        "SELECT order_id, CASE WHEN flag = 1 THEN score ELSE 0 END AS sort_key "
        "FROM orders ORDER BY sort_key LIMIT 5", str(bound.model.id),
    )
    # The parser can retain only one input; emulate the non-float-first case.
    bound.logical_query.select_expressions[1].inner_column = "flag"

    reason = await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE)))

    assert reason is not None and "floating-point comparison behaviour" in reason
    assert "compared fields score" in reason


@pytest.mark.asyncio
async def test_ordered_bare_non_float_alias_can_use_other_connection(source_is):
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = "postgresql"
    source_is(source)
    bound = _bound(dims=["flag"], types={"flag": "boolean", "sort_key": "boolean"})
    bound.logical_query = parse_sql_to_ir(
        "SELECT flag AS sort_key FROM orders ORDER BY sort_key", str(bound.model.id),
    )

    reason = await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE)))

    assert reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize("artifact_kind", ["aggregate", "pocket"])
@pytest.mark.parametrize("sql,dimensions,measure_type,refused", [
    ("SELECT region, SUM(units) AS total FROM orders GROUP BY region ORDER BY total", ["region"], "integer", False),
    ("SELECT region, MAX(units) AS m FROM orders GROUP BY region ORDER BY m", ["region"], "double precision", True),
    ("SELECT region, MIN(units) AS m FROM orders GROUP BY region ORDER BY m", ["region"], "double precision", True),
    ("SELECT region, SUM(units) AS total FROM orders GROUP BY region ORDER BY total", ["region"], "double precision", True),
    ("SELECT o.units AS qty FROM orders o ORDER BY qty", ["units"], None, False),
    ("SELECT COUNT(*) AS total FROM orders ORDER BY total", [], None, False),
    ("SELECT COUNT(units) AS total FROM orders ORDER BY total", [], "double precision", False),
    ("SELECT COUNT(DISTINCT units) AS total FROM orders ORDER BY total", [], "double precision", True),
    ("SELECT region, SIN(SUM(units)) AS wave FROM orders GROUP BY region ORDER BY wave", ["region"], "integer", True),
    ("SELECT region, AVG(units) AS mean_units FROM orders GROUP BY region ORDER BY mean_units", ["region"], "integer", False),
    ("SELECT region, CEIL(SUM(units)) AS score FROM orders GROUP BY region ORDER BY score", ["region"], "integer", False),
    ("SELECT region, ROUND(SUM(units), 2) AS score FROM orders GROUP BY region ORDER BY score", ["region"], "numeric(18,2)", False),
    ("SELECT region, ROUND(SUM(units), 2) AS score FROM orders GROUP BY region ORDER BY score", ["region"], "double precision", True),
])
async def test_ordered_alias_uses_projection_result_type(
    source_is, artifact_kind, sql, dimensions, measure_type, refused,
):
    profile = {**CASE_SENSITIVE, **PG_AVERAGE} if "AVG(" in sql else CASE_SENSITIVE
    source = _conn(SOURCE_ID, profile)
    source.connection_type = "postgresql"
    source_is(source)
    bound = _bound(dims=dimensions, types={name: "integer" for name in dimensions})
    if measure_type:
        column_id = uuid.uuid4()
        measure = SimpleNamespace(name="units", source_column_id=column_id)
        bound.resolved_measures = [measure]
        bound.resolved_measures_by_name = {"units": measure}
        bound.deployed_shape = SimpleNamespace(columns_by_id={
            str(column_id): {"data_type": measure_type},
        })
    bound.logical_query = parse_sql_to_ir(sql, str(bound.model.id))
    target = _conn(TARGET_CONN_ID, profile)
    db = _TypedDb(target, measure, measure_type) if "AVG(" in sql else _Db(target)

    reason = await parity_refusal(
        bound, _artifact(), db,
        artifact_kind=artifact_kind,
    )

    assert (reason is not None) is refused
    if refused:
        assert "floating-point comparison behaviour" in reason
        if "SIN(SUM(" in sql:
            assert "compared fields units" in reason


@pytest.mark.parametrize("source_type,scale", [("postgresql", 2), ("redshift", 5)])
def test_ordered_rounding_alias_preserves_source_numeric_type(source_type, scale):
    from sqlglot import exp

    from src.routing.cross_connection_parity import _ordered_alias_type

    result_type, _, unsafe, _, _ = _ordered_alias_type(
        "ROUND(units, 2) AS score", "score", {"units": "DECIMAL(18,5)"},
        source_type, "postgresql",
    )

    assert not unsafe
    assert exp.DataType.build(result_type) == exp.DataType.build(f"DECIMAL(18,{scale})")


@pytest.mark.asyncio
@pytest.mark.parametrize("artifact_kind", ["aggregate", "pocket"])
@pytest.mark.parametrize("target_type,different_probe", [
    ("bigquery", False), ("sqlserver", True),
])
async def test_ordered_wrapped_average_requires_exact_average_parity(
    source_is, artifact_kind, target_type, different_probe,
):
    profile = {**CASE_SENSITIVE, **PG_AVERAGE}
    source = _conn(SOURCE_ID, profile)
    source.connection_type = "postgresql"
    source_is(source)
    target = _conn(TARGET_CONN_ID, {**CASE_SENSITIVE, **(TSQL_AVERAGE if different_probe else PG_AVERAGE)})
    target.connection_type = target_type
    bound = _bound(dims=["region"], types={"region": "integer"})
    column_id = uuid.uuid4()
    measure = SimpleNamespace(name="units", source_column_id=column_id)
    bound.resolved_measures = [measure]
    bound.resolved_measures_by_name = {"units": measure}
    bound.deployed_shape = SimpleNamespace(columns_by_id={str(column_id): {"data_type": "integer"}})
    bound.logical_query = parse_sql_to_ir(
        "SELECT region, CEIL(AVG(units)) AS score FROM orders GROUP BY region ORDER BY score DESC LIMIT 1",
        str(bound.model.id),
    )

    reason = await parity_refusal(
        bound, _artifact(), _TypedDb(target, measure, "integer"), artifact_kind=artifact_kind,
    )

    refused = target_type == "bigquery" or artifact_kind == "pocket"
    assert (reason is not None) is refused
    if refused:
        assert "floating-point comparison behaviour" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("literal", ["'fixed'", "15", "TRUE", "NULL"])
@pytest.mark.parametrize("artifact_kind", ["aggregate", "pocket"])
async def test_ordered_constant_alias_needs_no_comparison_proof(source_is, literal, artifact_kind):
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = "postgresql"
    source_is(source)
    bound = _bound(dims=["region"], types={"region": "integer"})
    bound.logical_query = parse_sql_to_ir(
        f"SELECT region, {literal} AS sort_key FROM orders ORDER BY sort_key, region",
        str(bound.model.id),
    )

    reason = await parity_refusal(
        bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_INSENSITIVE)), artifact_kind=artifact_kind,
    )

    assert reason is None


@pytest.mark.asyncio
# A bare decimal is exact NUMERIC on PostgreSQL but FLOAT64 on BigQuery.
@pytest.mark.parametrize("constant", ["CAST(0.1 AS REAL)", "0.1"])
async def test_ordered_float_constant_pocket_uses_source(source_is, constant):
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = "postgresql"
    source_is(source)
    target = _conn(TARGET_CONN_ID, CASE_SENSITIVE)
    target.connection_type = "bigquery"
    bound = _bound(dims=["region"], types={"region": "integer"})
    bound.logical_query = parse_sql_to_ir(
        f"SELECT region, {constant} AS sort_key FROM orders ORDER BY sort_key, region",
        str(bound.model.id),
    )

    reason = await parity_refusal(bound, _artifact(), _Db(target), artifact_kind="pocket")

    assert reason is not None and "floating-point comparison behaviour" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("expression", ["RANDOM()", "CURRENT_DATE()"])
async def test_ordered_volatile_alias_still_needs_comparison_proof(source_is, expression):
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = "postgresql"
    source_is(source)
    bound = _bound()
    bound.logical_query = parse_sql_to_ir(
        f"SELECT {expression} AS sort_key FROM orders ORDER BY sort_key", str(bound.model.id),
    )

    reason = await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE)))

    assert reason is not None and "floating-point comparison behaviour" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("artifact_kind", ["aggregate", "pocket"])
async def test_ordered_timestamp_aggregate_alias_uses_time_zone_profile(source_is, artifact_kind):
    source_profile = {**CASE_SENSITIVE, "date_of_late_utc": "2024-01-31"}
    target_profile = {**source_profile, "date_of_late_utc": "2024-02-01"}
    source = _conn(SOURCE_ID, source_profile)
    source.connection_type = "postgresql"
    source_is(source)
    bound = _bound(dims=["region"], types={"region": "integer"})
    column_id = uuid.uuid4()
    measure = SimpleNamespace(name="event_ts", source_column_id=column_id)
    bound.resolved_measures = [measure]
    bound.resolved_measures_by_name = {"event_ts": measure}
    bound.deployed_shape = SimpleNamespace(columns_by_id={
        str(column_id): {"data_type": "timestamp with time zone"},
    })
    bound.logical_query = parse_sql_to_ir(
        "SELECT region, MAX(event_ts) AS latest FROM orders GROUP BY region ORDER BY latest DESC LIMIT 1",
        str(bound.model.id),
    )

    target = _conn(TARGET_CONN_ID, target_profile)
    target.connection_type = "postgresql"
    reason = await parity_refusal(
        bound, _artifact(), _Db(target), artifact_kind=artifact_kind,
    )

    assert reason is not None and "time-sensitive timestamp fields" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("artifact_kind", ["aggregate", "pocket"])
async def test_ordered_text_result_alias_uses_text_profile(source_is, artifact_kind):
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = "postgresql"
    source_is(source)
    bound = _bound()
    column_id = uuid.uuid4()
    measure = SimpleNamespace(name="units", source_column_id=column_id)
    bound.resolved_measures = [measure]
    bound.resolved_measures_by_name = {"units": measure}
    bound.deployed_shape = SimpleNamespace(columns_by_id={
        str(column_id): {"data_type": "integer"},
    })
    bound.logical_query = parse_sql_to_ir(
        "SELECT CAST(units AS TEXT) AS label FROM orders ORDER BY label", str(bound.model.id),
    )

    reason = await parity_refusal(
        bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_INSENSITIVE)), artifact_kind=artifact_kind,
    )

    assert reason is not None and "measured: text" in reason


@pytest.mark.asyncio
async def test_ordered_alias_without_parsed_lineage_uses_generic_refusal(source_is):
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = "postgresql"
    source_is(source)
    bound = _bound(types={"flag": "boolean"})
    bound.logical_query.order_by = [("sort_key", "asc")]
    bound.logical_query.select_expressions = [SimpleNamespace(
        alias="sort_key", inner_column="flag", classification="passthrough",
        raw_text="CASE WHEN flag = 1 THEN score ELSE 0 END AS sort_key",
    )]

    reason = await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE)))

    assert reason is not None and "floating-point comparison behaviour for compared fields" in reason
    assert "score" not in reason


@pytest.mark.asyncio
async def test_mandatory_hidden_float_filter_has_generic_reason(source_is):
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = "postgresql"
    source_is(source)
    bound = _bound(types={"secret_score": "double precision"})
    bound.resolved_filters = [SimpleNamespace(dimension_name="secret_score", mandatory=True)]
    reason = await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE)))
    assert reason is not None and "floating-point comparison behaviour" in reason
    assert "secret_score" not in reason
    from src.api._sql_disclosure import consumer_route_reason

    assert "floating-point comparisons" in consumer_route_reason("source", reason, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("target_profile", [CASE_INSENSITIVE, CASE_SENSITIVE])
async def test_mandatory_hidden_text_filter_has_generic_reason(source_is, target_profile):
    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))
    bound = _bound(types={"secret_region": "text"})
    bound.resolved_filters = [SimpleNamespace(dimension_name="secret_region", mandatory=True)]
    reason = await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, target_profile)))
    assert reason is not None and "text fields" in reason
    assert "secret_region" not in reason


@pytest.mark.asyncio
async def test_old_redshift_arithmetic_profile_requires_new_connection_test(source_is):
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = "redshift"
    del source.config[PROFILE_CONFIG_KEY]["family_versions"][ARITHMETIC]
    source_is(source)
    bound = _bound()
    bound.logical_query.raw_query = "SELECT units / 2 FROM orders"
    target = _conn(TARGET_CONN_ID, CASE_SENSITIVE)
    target.connection_type = "redshift"

    reason = await parity_refusal(bound, _artifact(), _Db(target))
    assert reason is not None and "new connection test to measure guarded division" in reason
    from src.api._sql_disclosure import consumer_route_reason

    assert "for arithmetic." in consumer_route_reason("source", reason, [])


@pytest.mark.asyncio
async def test_round_only_query_ignores_previous_native_division_difference(source_is):
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = "postgresql"
    source_is(source)
    bound = _bound()
    bound.logical_query.raw_query = "SELECT ROUND(qty) FROM sales"
    target = _conn(TARGET_CONN_ID, dict(CASE_SENSITIVE))
    target.connection_type = "snowflake"
    assert await parity_refusal(bound, _artifact(), _Db(target)) is None


@pytest.mark.asyncio
async def test_cross_connection_float_copy_and_decimal_filter_stay_allowed(source_is):
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.connection_type = "postgresql"
    source_is(source)
    bound = _bound(dims=["copy_float", "copy_decimal"], filters=["copy_decimal"])
    float_id, decimal_id = uuid.uuid4(), uuid.uuid4()
    bound.resolved_dimensions = [
        SimpleNamespace(name="copy_float", source_column_id=float_id),
        SimpleNamespace(name="copy_decimal", source_column_id=decimal_id),
    ]
    bound.deployed_shape = SimpleNamespace(columns_by_id={
        str(float_id): {"data_type": "double precision"},
        str(decimal_id): {"data_type": "numeric(18,4)"},
    })

    assert await parity_refusal(
        bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE)),
    ) is None


@pytest.mark.asyncio
async def test_an_unresolvable_source_is_never_alike(source_is):
    source_is(None)

    assert await parity_refusal(
        _bound(dims=["region"], types={"region": "VARCHAR"}),
        _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE)),
    ) is not None


# ---------------------------------------------------------------------------
# Through the router: the same aggregate answers when the measured behaviour
# matches and is declined, with the reason, when it does not.
# ---------------------------------------------------------------------------

def _router_case(dim_type):
    from conftest import make_agg_col, make_aggregate, make_dimension, make_measure
    from test_query_flow import _bind

    m = make_measure("revenue")
    d = make_dimension("country")
    agg = make_aggregate(["country"], [make_agg_col(m)])
    bound = _bind("SELECT country, SUM(revenue) FROM sales GROUP BY country", [m], [d])
    bound.dim_type_by_name = {"country": dim_type}
    return agg, bound, empty_metadata_session()


@pytest.mark.asyncio
@pytest.mark.parametrize("target_results, dim_type, expected_route", [
    (CASE_INSENSITIVE, "VARCHAR", "source"),
    (None, "VARCHAR", "source"),
    (CASE_SENSITIVE, "VARCHAR", "aggregate"),
    (CASE_INSENSITIVE, "INT64", "aggregate"),
])
async def test_router_declines_a_text_query_when_behaviour_differs(
    monkeypatch, target_results, dim_type, expected_route,
):
    from unittest.mock import AsyncMock, patch

    from src.routing.router import route_query

    agg, bound, db = _router_case(dim_type)
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    target = _conn(TARGET_CONN_ID, None if target_results is None else dict(target_results))

    async def _connections(_artifact, _db):
        return source, target

    async def _no_own_collations(_bound, _fields, _db, _source):
        return []

    monkeypatch.setattr("src.routing.cross_connection_parity.artifact_connections", _connections)
    monkeypatch.setattr("src.routing.cross_connection_parity.own_collation_fields", _no_own_collations)
    with patch("src.routing.aggregate_matcher.load_active_aggregates", new_callable=AsyncMock) as load:
        load.return_value = [agg]
        decision = await route_query(bound, db)

    assert decision.route_type == expected_route
    if expected_route == "source":
        assert "4.17" in decision.reason and "country" in decision.reason


# ---------------------------------------------------------------------------
# Averages and time zones (constitution 4.17, owner R3/R4 via option C).
# ---------------------------------------------------------------------------

PG_AVERAGE = {
    "int_sum_overflow": "2147483648",
    "bigint_sum_overflow": "9223372036854775808", "bigint_sum_underflow": "-9223372036854775809",
    "avg_int_third": "0.66666666666666666667", "rollup_int_third": "0.66666666666666666667",
    "avg_int_negative_half": "-1.5", "rollup_int_negative_half": "-1.5",
    "avg_decimal_third": "1.6666666666666667", "rollup_decimal_third": "1.6666666666666667",
}
# SQL Server: AVG of whole numbers drops the fraction; its roll-up does not.
TSQL_AVERAGE = {**PG_AVERAGE, "avg_int_third": "0", "avg_int_negative_half": "-1"}


def _avg_bound(measure_type, *, explicit=None):
    measure = SimpleNamespace(name="qty", default_agg="avg", source_column_id=uuid.uuid4())
    items = [] if explicit is None else [SimpleNamespace(
        classification="analytical", agg_function=explicit, inner_column="qty", inner_aggregates=[],
    )]
    bound = _bound()
    bound.resolved_measures = [measure]
    bound.logical_query = SimpleNamespace(
        order_by=[], select_expressions=items, having_raw=None,
    )
    return bound, measure, measure_type


class _TypedDb(_Db):
    def __init__(self, target_conn, measure, data_type):
        super().__init__(target_conn)
        self._row = (measure.source_column_id, data_type)

    async def execute(self, _stmt):
        if _stmt.column_descriptions[0].get("entity") is DataSource:
            return SimpleNamespace(scalar_one_or_none=lambda: SOURCE_ID)
        column = SimpleNamespace(model_table_id=TABLE_ID, column_name="qty", id=self._row[0], data_type=self._row[1], source_collation="__database_default__")
        return SimpleNamespace(all=lambda: [self._row], scalars=lambda: SimpleNamespace(all=lambda: [column]))


@pytest.mark.asyncio
@pytest.mark.parametrize("data_type, explicit, refused", [
    ("integer", None, True),      # whole-number average differs on SQL Server
    ("numeric(10,2)", None, False),  # the decimal pair agrees
    ("double precision", None, True),
    ("integer", "sum", False),   # the query sums the measure, it does not average it
])
async def test_an_average_follows_the_measured_source_arithmetic(source_is, data_type, explicit, refused):
    same = _conn(TARGET_CONN_ID, TSQL_AVERAGE)
    source_is(same)
    bound, measure, _ = _avg_bound(data_type, explicit=explicit)

    reason = await parity_refusal(bound, _artifact(), _TypedDb(same, measure, data_type))

    assert (reason is not None) is refused
    if refused:
        assert "averages of qty" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("column_type, target_date, refused", [
    ("timestamptz", "2024-02-01", True),
    ("timestamptz", "2024-01-31", False),
    ("date", "2024-02-01", False),
])
async def test_a_period_roll_up_of_a_timestamp_needs_the_same_measured_time_zone(
    source_is, column_type, target_date, refused,
):
    utc = {"date_of_late_utc": "2024-01-31", "month_of_late_utc": "2024-01-01",
           "date_of_late_utc_summer": "2024-07-31", "month_of_late_utc_summer": "2024-07-01",
           "time_zone_calendar_2024": "[2024-01-31T23:30:00, 2024-03-31T23:30:00]"}
    source_is(_conn(SOURCE_ID, utc))
    target = _conn(TARGET_CONN_ID, {**utc, "date_of_late_utc": target_date})
    bound = _bound(types={"ordered_at": column_type})
    bound.logical_query = SimpleNamespace(order_by=[], time_period_grains=[("month", "ordered_at")])

    reason = await parity_refusal(bound, _artifact(), _Db(target))

    assert (reason is not None) is refused
    if refused:
        assert "time-sensitive timestamp fields" in reason
        assert "ordered_at" not in reason



# ---------------------------------------------------------------------------
# G22-R1-01: every serving path runs the check, row security included; the
# security predicate's own text columns count as text the storing database
# compares. G22-R1-02: a pocket runs AVG itself, so it is compared AVG to AVG.
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_text_security_column_uses_the_text_family_even_when_the_query_does_not(source_is):
    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))
    bound = _bound(dims=["year"], types={"year": "INT64", "region_code": "VARCHAR"})

    reason = await parity_refusal(
        bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_INSENSITIVE)), security_columns=("region_code",),
    )

    assert reason is not None and "row-security column's text comparison" in reason
    assert "region_code" not in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("target_results, expected_route", [
    (CASE_INSENSITIVE, "source"),
    (CASE_SENSITIVE, "pocket"),
])
async def test_row_security_pocket_is_declined_when_text_behaviour_differs(
    monkeypatch, target_results, expected_route,
):
    from unittest.mock import AsyncMock, patch

    from conftest import make_dimension, make_measure
    from src.ir.logical_query import PocketMatchResult
    from src.routing.router import route_query
    from test_bug_8018_rls_pocket_serving import (
        _PATCH_LOAD, _PATCH_POCKET, _PATCH_REWRITE, _north_rule_principal_db, _pocket,
    )
    from test_query_flow import _bind
    from test_row_security_routing import _PATCH_OWNERS, _load_text_security_metadata

    bound = _bind(
        "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code",
        [make_measure("revenue")], [make_dimension("region_code")],
    )
    bound.dim_type_by_name = {"region_code": "VARCHAR"}
    _rule, principal, db = _north_rule_principal_db()
    source, target = _conn(SOURCE_ID, CASE_SENSITIVE), _conn(TARGET_CONN_ID, dict(target_results))

    async def _connections(_artifact, _db):
        return source, target

    async def _no_own_collations(_bound, _fields, _db, _source, **_kwargs):
        return []

    # This profile-only fixture has no deployed graph. Supply its typed
    # metadata dependency; the real identity/collation owner is
    # exercised without this stub by the unprojected-field guard below.
    monkeypatch.setattr("src.routing.cross_connection_parity._security_fields", AsyncMock(return_value={
        "region_code": SimpleNamespace(data_type="VARCHAR",
            source_column_id=COLUMN_IDS["region"]),
    }))
    monkeypatch.setattr(_PATCH_OWNERS, _load_text_security_metadata)
    monkeypatch.setattr("src.routing.cross_connection_parity.artifact_connections", _connections)
    monkeypatch.setattr("src.routing.cross_connection_parity.own_collation_fields", _no_own_collations)
    with (
        patch(_PATCH_LOAD, new_callable=AsyncMock, return_value=[]),
        patch(_PATCH_POCKET, new_callable=AsyncMock,
              return_value=PocketMatchResult(pocket=_pocket("SELECT * FROM sales WHERE region_code = 'NORTH'"))),
        patch(_PATCH_REWRITE, return_value="SELECT region_code, SUM(revenue) FROM pocket_tbl GROUP BY region_code"),
    ):
        decision = await route_query(bound, db, principal=principal)

    assert decision.route_type == expected_route


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, refused", [("pocket", True), ("aggregate", False)])
async def test_a_pocket_average_is_compared_with_the_storing_databases_own_avg(source_is, kind, refused):
    # Target: AVG of whole numbers drops the fraction, its roll-up does not
    # (Redshift-like). A pocket runs AVG there; an aggregate runs the roll-up.
    source_is(_conn(SOURCE_ID, PG_AVERAGE))
    target = _conn(TARGET_CONN_ID, TSQL_AVERAGE)
    bound, measure, data_type = _avg_bound("integer", explicit="avg")

    reason = await parity_refusal(bound, _artifact(), _TypedDb(target, measure, data_type), artifact_kind=kind)

    assert (reason is not None) is refused


@pytest.mark.asyncio
async def test_a_same_connection_pocket_never_differs_in_averages(source_is):
    same = _conn(TARGET_CONN_ID, TSQL_AVERAGE)
    source_is(same)
    bound, measure, data_type = _avg_bound("integer")

    assert await parity_refusal(bound, _artifact(), _TypedDb(same, measure, data_type), artifact_kind="pocket") is None


@pytest.mark.asyncio
async def test_stale_average_probe_requires_new_connection_test(source_is):
    """Bug-13408: old AVG evidence sends an affected pocket query to source."""
    same = _conn(TARGET_CONN_ID, TSQL_AVERAGE)
    source_is(same)
    bound, measure, data_type = _avg_bound("integer")
    same.config[PROFILE_CONFIG_KEY].pop("family_versions")

    reason = await parity_refusal(
        bound, _artifact(), _TypedDb(same, measure, data_type), artifact_kind="pocket",
    )
    assert "needs a new connection test" in reason

    same.config[PROFILE_CONFIG_KEY]["family_versions"] = {AVERAGE: AVERAGE_PROBE_VERSION}
    assert await parity_refusal(
        bound, _artifact(), _TypedDb(same, measure, data_type), artifact_kind="pocket",
    ) is None


@pytest.mark.asyncio
async def test_an_average_only_in_having_is_compared_too(source_is):
    """G22-R1-05: the matcher's own statistic rule decides what is averaged,
    HAVING included; a second copy of the rule had missed it."""
    same = _conn(TARGET_CONN_ID, TSQL_AVERAGE)
    source_is(same)
    bound, measure, data_type = _avg_bound("integer")
    measure.default_agg = "sum"
    bound.logical_query.having_raw = "HAVING AVG(qty) > 1"  # as the parser keeps it

    reason = await parity_refusal(bound, _artifact(), _TypedDb(same, measure, data_type))

    assert reason is not None and "averages of qty" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("target_results, expected_route", [
    (CASE_INSENSITIVE, "source"),
    (CASE_SENSITIVE, "aggregate"),
])
async def test_row_security_aggregate_is_declined_when_text_behaviour_differs(
    monkeypatch, target_results, expected_route,
):
    """G22-R1-01: the row-security aggregate route runs the behaviour check."""
    from unittest.mock import AsyncMock, patch

    from conftest import make_agg_col, make_aggregate, make_dimension, make_measure
    from src.routing.router import route_query
    from test_bug_8018_rls_pocket_serving import _PATCH_LOAD, _north_rule_principal_db
    from test_query_flow import _bind
    from test_row_security_routing import _PATCH_OWNERS, _load_text_security_metadata

    m = make_measure("revenue")
    bound = _bind(
        "SELECT region_code, SUM(revenue) FROM sales GROUP BY region_code",
        [m], [make_dimension("region_code")],
    )
    bound.dim_type_by_name = {"region_code": "VARCHAR"}
    agg = make_aggregate(["region_code"], [make_agg_col(m)])
    _rule, principal, db = _north_rule_principal_db()
    source, target = _conn(SOURCE_ID, CASE_SENSITIVE), _conn(TARGET_CONN_ID, dict(target_results))

    async def _connections(_artifact, _db):
        return source, target

    async def _no_own_collations(_bound, _fields, _db, _source, **_kwargs):
        return []

    # This profile-only fixture has no deployed graph. Supply its typed
    # metadata dependency; the real identity/collation owner is
    # exercised without this stub by the unprojected-field guard below.
    monkeypatch.setattr("src.routing.cross_connection_parity._security_fields", AsyncMock(return_value={
        "region_code": SimpleNamespace(data_type="VARCHAR",
            source_column_id=COLUMN_IDS["region"]),
    }))
    monkeypatch.setattr(_PATCH_OWNERS, _load_text_security_metadata)
    monkeypatch.setattr("src.routing.cross_connection_parity.artifact_connections", _connections)
    monkeypatch.setattr("src.routing.cross_connection_parity.own_collation_fields", _no_own_collations)
    with patch(_PATCH_LOAD, new_callable=AsyncMock, return_value=[agg]):
        decision = await route_query(bound, db, principal=principal)

    assert decision.route_type == expected_route


@pytest.mark.asyncio
async def test_unknown_column_collation_fails_closed_even_when_profiles_match(source_is):
    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))
    reason = await parity_refusal(
        _bound(dims=["region"], types={"region": "text"}), _artifact(),
        _Db(_conn(TARGET_CONN_ID, dict(CASE_SENSITIVE)), {"region": None}),
    )
    assert reason is not None and "own column collation" in reason


@pytest.mark.asyncio
async def test_ordinary_timestamp_filter_uses_time_zone_profile(source_is):
    source_profile = {"date_of_late_utc": "2024-01-31", "month_of_late_utc": "2024-01-01"}
    target_profile = {**source_profile, "date_of_late_utc": "2024-02-01"}
    source_is(_conn(SOURCE_ID, source_profile))
    bound = _bound(filters=["event_ts"], types={"event_ts": "TIMESTAMP WITH TIME ZONE"})
    bound.logical_query.raw_query = "SELECT COUNT(*) FROM events WHERE event_ts >= '2024-02-01 00:00:00'"
    reason = await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, target_profile)))
    assert reason is not None and "time-sensitive timestamp fields" in reason
    assert "event_ts" not in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("source_dialect,source_type,target_dialect,used,same_connection", [
    ("snowflake", "TIMESTAMP_NTZ", "postgresql", True, False),
    ("snowflake", "TIMESTAMP_NTZ", "snowflake", True, False),
    ("snowflake", "TIMESTAMP_NTZ", "snowflake", True, True),
    ("postgresql", "TIMESTAMP(6)", "bigquery", True, False),
    ("sqlserver", "DATETIME2(7)", "postgresql", True, False),
    ("sqlserver", "TIME(7)", "postgresql", True, False),
    ("snowflake", "DATE", "postgresql", True, False),
    ("snowflake", "TIMESTAMP_NTZ", "postgresql", False, False),
])
async def test_timestamp_grain_copy_is_not_declined_for_precision_alone(
    source_is, source_dialect, source_type, target_dialect, used, same_connection,
):
    """Bug-13429: declared temporal precision alone does not refuse a copy."""
    profile = {
        **CASE_SENSITIVE,
        "date_of_late_utc": "2024-01-31", "month_of_late_utc": "2024-01-01",
        "date_of_late_utc_summer": "2024-07-31", "month_of_late_utc_summer": "2024-07-01",
        "time_zone_calendar_2024": "[2024-01-31T23:30:00, 2024-03-31T23:30:00]",
    }
    source = _conn(SOURCE_ID, profile)
    source.connection_type = source_dialect
    target = _conn(SOURCE_ID if same_connection else TARGET_CONN_ID, profile)
    target.connection_type = target_dialect
    source_is(source)
    bound = _bound(dims=["event_ts"] if used else ["region"],
                   types={"event_ts": source_type, "region": "INTEGER"})
    bound.logical_query.grain = ["event_ts"] if used else ["region"]
    reason = await parity_refusal(bound, _artifact(), _Db(target))
    assert reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize("source_type", [
    "TIMESTAMP_NTZ(9)",
    "DATE",
    "TIMESTAMP_NTZ(6)",
    None,
])
async def test_calculated_measure_copy_is_not_declined_for_precision_alone(
    source_is, source_type,
):
    """Bug-13429: dependency precision alone does not refuse a copy."""
    profile = {
        **CASE_SENSITIVE,
        "date_of_late_utc": "2024-01-31", "month_of_late_utc": "2024-01-01",
        "date_of_late_utc_summer": "2024-07-31", "month_of_late_utc_summer": "2024-07-01",
        "time_zone_calendar_2024": "[2024-01-31T23:30:00, 2024-03-31T23:30:00]",
    }
    source = _conn(SOURCE_ID, profile)
    source.connection_type = "snowflake"
    target = _conn(TARGET_CONN_ID, profile)
    target.connection_type = "bigquery"
    source_is(source)
    bound = _bound()
    bound.model.deployed_version_id = uuid.uuid4()
    column_id = uuid.uuid4()
    base = SimpleNamespace(
        name="latest_ts", measure_type="standard", source_column_id=column_id,
        default_agg="max",
    )
    calculated = SimpleNamespace(
        name="latest_ts_copy", measure_type="calculated", source_column_id=None,
        expression='measure("latest_ts")', default_agg="sum",
    )
    bound.resolved_measures = [calculated]
    bound.resolved_measures_by_name = {calculated.name: calculated}
    bound.deployed_shape = SimpleNamespace(
        measures=[base, calculated],
        columns_by_id={str(column_id): {"data_type": source_type}} if source_type else {},
    )

    reason = await parity_refusal(bound, _artifact(), _Db(target))

    assert reason is None


@pytest.mark.asyncio
async def test_arithmetic_expression_consumes_arithmetic_profile(source_is):
    src = {"int_division": "-3", "decimal_to_int": "-2", "float_to_int": "-2"}
    target = {**src, "int_division": "-3.5"}
    source_is(_conn(SOURCE_ID, src))
    bound = _bound()
    bound.logical_query.raw_query = "SELECT qty / 2 FROM sales"
    assert await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, target))) is not None


@pytest.mark.asyncio
async def test_sum_ignores_legacy_overflow_profile(source_is):
    source_is(_conn(SOURCE_ID, {"int_sum_overflow": "error:DataError"}))
    bound = _bound()
    bound.logical_query.raw_query = "SELECT SUM(qty) FROM sales"
    assert await parity_refusal(
        bound, _artifact(), _Db(_conn(TARGET_CONN_ID, {"int_sum_overflow": "2147483648"})),
    ) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("target_overflow", [
    "raises_on_overflow",
    "9223372036854775808",
    "error:ProgrammingError",
])
async def test_cross_connection_sum_ignores_old_overflow_outcomes(
    source_is, target_overflow,
):
    source = {**CASE_SENSITIVE, "bigint_sum_overflow": "raises_on_overflow"}
    target = {**CASE_SENSITIVE, "bigint_sum_overflow": target_overflow}
    source_is(_conn(SOURCE_ID, source))
    bound = _bound()
    bound.logical_query.raw_query = "SELECT SUM(qty) FROM sales"
    reason = await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, target)))
    assert reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stat", ["sum", "avg"])
async def test_two_grain_databricks_widened_rollup_follows_owner_ruling(stat, source_is):
    grain_totals = (9223372036854775807, 1)
    widened_rollup = str(sum(grain_totals))
    source = {**CASE_SENSITIVE, **PG_AVERAGE, "bigint_sum_overflow": "raises_on_overflow"}
    target = {**CASE_SENSITIVE, **PG_AVERAGE,
              "bigint_sum_overflow": "raises_on_overflow",
              "rollup_bigint_sum_overflow": widened_rollup}
    source_is(_conn(SOURCE_ID, source))
    bound, measure, data_type = _avg_bound("bigint")
    measure.default_agg = stat
    bound.logical_query.raw_query = f"SELECT {stat.upper()}(qty) FROM sales"
    # Old profiles may still carry overflow results; they do not gate SUM.
    reason = await parity_refusal(bound, _artifact(), _TypedDb(_conn(TARGET_CONN_ID, target), measure, data_type))
    assert reason is None
    target["bigint_sum_overflow"] = widened_rollup
    reason = await parity_refusal(bound, _artifact(), _TypedDb(_conn(TARGET_CONN_ID, target), measure, data_type))
    assert reason is None


@pytest.mark.asyncio
async def test_unsorted_text_grouping_consults_empty_text_as_null(source_is):
    """Bug-13174: empty text stored as NULL merges groups with or without ORDER BY."""
    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))
    bound = _bound(dims=["region"], types={"region": "text"})
    target = _conn(TARGET_CONN_ID, {**CASE_SENSITIVE, "empty_is_null": "1"})

    reason = await parity_refusal(bound, _artifact(), _Db(target, {"region": "__database_default__"}))

    assert reason is not None and "empty text" in reason and "NULL ordering" not in reason


@pytest.mark.asyncio
async def test_top_n_null_ordering_consumes_nulls_profile(source_is):
    source = {"null_order_asc": "[1, 2, null]", "null_order_desc": "[2, 1, null]", "empty_is_null": "0"}
    target = {**source, "null_order_asc": "[null, 1, 2]"}
    source_is(_conn(SOURCE_ID, source))
    bound = _bound(order_by=[("rank", "asc")], types={"rank": "INTEGER"})
    bound.logical_query.limit = 1
    bound.logical_query.raw_query = "SELECT rank FROM orders ORDER BY rank ASC LIMIT 1"

    reason = await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, target)))

    assert reason is not None and "NULL ordering" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("artifact_kind", ["aggregate", "pocket"])
async def test_unlimited_sort_consults_measured_null_order(source_is, artifact_kind):
    """Bug-13064: unlimited sorts require NULL parity; unordered reads do not."""
    source = CASE_SENSITIVE
    target = {**source, "null_order_asc": "[null, 1, 2]"}
    source_is(_conn(SOURCE_ID, source))
    target_conn = _conn(TARGET_CONN_ID, target)
    bound = _bound(order_by=[("rank", "asc")], types={"rank": "INTEGER"})
    bound.logical_query.limit = None
    bound.logical_query.raw_query = "SELECT rank FROM orders ORDER BY rank ASC"

    reason = await parity_refusal(
        bound, _artifact(), _Db(target_conn), artifact_kind=artifact_kind,
    )

    assert reason is not None and "NULL ordering" in reason

    unordered = _bound(types={"rank": "INTEGER"})
    unordered.logical_query.raw_query = "SELECT rank FROM orders"
    assert await parity_refusal(
        unordered, _artifact(), _Db(target_conn), artifact_kind=artifact_kind,
    ) is None


@pytest.mark.asyncio
async def test_explicit_null_placement_without_order_tuple_consults_null_profile(source_is):
    """Bug-13064: aggregate-admitted raw NULL placement still needs parity."""
    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))
    target = {**CASE_SENSITIVE, "null_order_asc": "[null, 1, 2]"}
    bound = _bound(types={"rank": "INTEGER"})
    bound.logical_query.has_unresolvable_order = True
    bound.logical_query.raw_query = (
        "SELECT rank FROM orders ORDER BY rank ASC NULLS FIRST"
    )

    reason = await parity_refusal(
        bound, _artifact(), _Db(_conn(TARGET_CONN_ID, target)),
        artifact_kind="aggregate",
    )

    assert reason is not None and "NULL ordering" in reason


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", [
    "SELECT CAST(-2.5 AS INTEGER) FROM sales",
    "SELECT CAST(qty AS INTEGER) FROM sales",
    "SELECT ROUND(qty) FROM sales",
    "SELECT TRUNC(qty) FROM sales",
    "SELECT FLOOR(qty) FROM sales",
    "SELECT CEIL(qty) FROM sales",
])
async def test_f2_casts_and_rounding_require_measured_arithmetic(source_is, sql):
    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))
    bound = _bound()
    bound.logical_query.raw_query = sql
    target = {**CASE_SENSITIVE, "decimal_to_int": "-2", "round_float_half": "-3"}
    reason = await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, target)), artifact_kind="pocket")
    assert reason is not None and "arithmetic expressions" in reason
    assert await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE)),
                                artifact_kind="pocket") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stat", ["sum", "count", "avg"])
@pytest.mark.parametrize("raw", ["SELECT qty FROM sales", ""])
async def test_f3_generated_rollups_ignore_old_overflow_results(source_is, stat, raw):
    source_is(_conn(SOURCE_ID, {**CASE_SENSITIVE, **PG_AVERAGE}))
    bound, measure, data_type = _avg_bound("integer")
    measure.default_agg = stat
    bound.logical_query.raw_query = raw
    target = _conn(TARGET_CONN_ID, {**CASE_SENSITIVE, **PG_AVERAGE,
                                    "int_sum_overflow": "error:DataError"})
    reason = await parity_refusal(bound, _artifact(), _TypedDb(target, measure, data_type))
    assert reason is None


@pytest.mark.asyncio
async def test_f3_count_override_and_count_star_ignore_old_overflow_results(source_is):
    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))
    target = _conn(TARGET_CONN_ID, {**CASE_SENSITIVE, "int_sum_overflow": "error:DataError"})
    bound = _bound()
    bound.logical_query.select_expressions = [SimpleNamespace(classification="literal", agg_function="count")]
    bound.logical_query.raw_query = "SELECT COUNT(*) FROM sales"
    assert await parity_refusal(bound, _artifact(), _Db(target)) is None
    bound, measure, _ = _avg_bound("integer")
    measure.default_agg = "min"
    bound.logical_query.select_expressions = [SimpleNamespace(
        classification="analytical", inner_column="qty", agg_function="count",
    )]
    assert await parity_refusal(bound, _artifact(), _Db(target)) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('stat', ['min', 'max', 'count_distinct'])
@pytest.mark.parametrize('placement', ['select', 'default', 'having', 'filter'])
async def test_bug12402_text_measure_operands_require_collation_parity(source_is, stat, placement):
    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))
    bound, measure, _ = _avg_bound('text')
    measure.default_agg = stat if placement == 'default' else 'count'
    logical = bound.logical_query
    if placement == 'select':
        logical.select_expressions = [SimpleNamespace(
            classification='analytical', inner_column='qty', agg_function=stat,
        )]
    elif placement == 'having':
        sql_stat = 'COUNT(DISTINCT qty)' if stat == 'count_distinct' else f'{stat}(qty)'
        logical.having_raw = f'HAVING {sql_stat} > 0'
    elif placement == 'filter':
        bound.resolved_measure_filters = [SimpleNamespace(measure_name='qty', effective_aggregation=stat)]
    reason = await parity_refusal(
        bound, _artifact(), _TypedDb(_conn(TARGET_CONN_ID, CASE_INSENSITIVE), measure, 'text'),
        artifact_kind='pocket',
    )
    assert reason is not None and 'text fields qty' in reason


@pytest.mark.asyncio
@pytest.mark.parametrize('data_type, collation, refused', [
    ('text', '__database_default__', False),
    ('text', 'case_insensitive', True),
    ('text', None, True),
    ('BIGINT', None, False),
])
async def test_bug12402_measure_input_type_and_column_collation(source_is, data_type, collation, refused):
    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))
    bound, measure, _ = _avg_bound(data_type)
    measure.default_agg = 'min'
    # A measure's declared result type may default to numeric even for text.
    measure.data_type = 'numeric'

    class Db(_TypedDb):
        async def execute(self, stmt):
            if stmt.column_descriptions[0].get("entity") is DataSource:
                return SimpleNamespace(scalar_one_or_none=lambda: SOURCE_ID)
            column = SimpleNamespace(id=measure.source_column_id, model_table_id=TABLE_ID, column_name="qty", data_type=data_type, source_collation=collation)
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [column]))

    reason = await parity_refusal(
        bound, _artifact(), Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE), measure, data_type),
        artifact_kind='pocket',
    )
    assert (reason is not None) is refused


@pytest.mark.asyncio
async def test_old_int64_overflow_result_does_not_decline_a_pocket(monkeypatch):
    from unittest.mock import AsyncMock, patch
    from conftest import make_measure
    from src.ir.logical_query import PocketMatchResult
    from src.routing.router import route_query
    from test_bug_8018_rls_pocket_serving import _PATCH_LOAD, _PATCH_POCKET, _PATCH_REWRITE, _pocket
    from test_query_flow import _bind

    bound = _bind('SELECT SUM(qty) FROM sales', [make_measure('qty')], [])
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    target = _conn(TARGET_CONN_ID, {**CASE_SENSITIVE, 'bigint_sum_overflow': 'error:DataError'})
    monkeypatch.setattr('src.routing.cross_connection_parity.artifact_connections', AsyncMock(return_value=(source, target)))
    pocket = _pocket('SELECT * FROM sales')
    with (
        patch(_PATCH_LOAD, new_callable=AsyncMock, return_value=[]),
        patch(_PATCH_POCKET, new_callable=AsyncMock, return_value=PocketMatchResult(pocket=pocket)),
        patch(_PATCH_REWRITE, return_value='SELECT SUM(qty) FROM pocket_tbl'),
    ):
        decision = await route_query(bound, empty_metadata_session())
    assert decision.route_type == 'pocket'
    assert decision.pocket_id == str(pocket.id)
    assert decision.pocket_skipped_reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize('published_type, published_collation, target_results, refused', [
    ('text', '__database_default__', CASE_INSENSITIVE, True),
    ('BIGINT', '__database_default__', CASE_INSENSITIVE, False),
    ('text', '__database_default__', CASE_SENSITIVE, False),
    ('text', 'case_sensitive_override', CASE_SENSITIVE, True),
])
async def test_bug12402_published_input_type_and_collation_survive_draft_edits(
    source_is, published_type, published_collation, target_results, refused,
):
    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))
    bound, measure, _ = _avg_bound(published_type)
    measure.default_agg = 'min'
    table_id, model_id = uuid.uuid4(), uuid.uuid4()
    bound.model = SimpleNamespace(id=model_id, deployed_version_id=uuid.uuid4(), deploy_epoch=1)
    bound.deployed_shape = SimpleNamespace(
        tables_by_id={str(table_id): {
            'id': str(table_id), 'model_id': str(model_id), 'physical_name': 'public.sales', 'source_id': str(DATA_SOURCE_ID), 'alias': 'sales',
        }},
        columns_by_id={str(measure.source_column_id): {
            'id': str(measure.source_column_id), 'model_table_id': str(table_id), 'column_name': 'qty',
            'data_type': published_type, 'source_collation': published_collation,
        }}, join_rows=[], user_defined_attribute_rows=[],
    )

    class NoDraftReads(_Db):
        async def execute(self, stmt):
            if stmt.column_descriptions[0].get('entity') is DataSource:
                return SimpleNamespace(scalar_one_or_none=lambda: SOURCE_ID)
            raise AssertionError('Parity must read the bound deployment, never editable column rows')

    reason = await parity_refusal(
        bound, _artifact(), NoDraftReads(_conn(TARGET_CONN_ID, target_results)), artifact_kind='pocket',
    )
    assert (reason is not None) is refused


@pytest.mark.asyncio
async def test_bug12402_unresolved_measure_expression_stays_on_source(source_is):
    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))
    bound, measure, _ = _avg_bound('text')
    measure.default_agg = 'min'
    measure.source_column_id = None
    measure.user_defined_attribute_id = uuid.uuid4()
    reason = await parity_refusal(
        bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE)), artifact_kind='pocket',
    )
    assert reason is not None and 'own column collation' in reason


@pytest.mark.asyncio
@pytest.mark.parametrize('published_type,draft_type,refused', [
    ('FLOAT', 'INTEGER', True), ('INTEGER', 'FLOAT', False),
])
async def test_bug12435_average_uses_published_type(source_is, published_type, draft_type, refused):
    from src.semantic.snapshot_resolver import _build_shape

    source_is(_conn(SOURCE_ID, PG_AVERAGE))
    bound, measure, _ = _avg_bound(published_type)
    model_id, table_id = uuid.uuid4(), uuid.uuid4()
    bound.model = SimpleNamespace(id=model_id, deployed_version_id=uuid.uuid4())
    bound.deployed_shape = _build_shape(model_id, {
        'tables': [{'id': str(table_id), 'physical_name': 'public.sales', 'source_id': str(DATA_SOURCE_ID), 'alias': 'sales'}],
        'columns': [{'id': str(measure.source_column_id), 'model_table_id': str(table_id),
                     'column_name': 'qty', 'data_type': published_type}],
    })
    db = _TypedDb(_conn(TARGET_CONN_ID, PG_AVERAGE), measure, draft_type)
    reason = await parity_refusal(bound, _artifact(), db)
    assert (reason is not None) is refused
    if refused:
        assert 'averages of qty' in reason


@pytest.mark.asyncio
@pytest.mark.parametrize('collation,refs_present,refused', [
    ('custom_ci', True, True), ('__database_default__', True, False),
    ('__database_default__', False, True),
])
async def test_bug12436_uda_refs_survive_unpublished_deletion(source_is, collation, refs_present, refused):
    from src.semantic.snapshot_resolver import _build_shape

    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))
    model_id, table_id, attribute_id, column_id = [uuid.uuid4() for _ in range(4)]
    bound = _bound(dims=['region'], types={'region': 'text'})
    dim = bound.resolved_dimensions[0]
    dim.source_column_id = None
    dim.user_defined_attribute_id = attribute_id
    bound.model = SimpleNamespace(id=model_id, deployed_version_id=uuid.uuid4())
    bound.deployed_shape = _build_shape(model_id, {
        'tables': [{'id': str(table_id), 'physical_name': 'public.sales', 'source_id': str(DATA_SOURCE_ID), 'alias': 'sales'}],
        'columns': [{'id': str(column_id), 'model_table_id': str(table_id),
                     'column_name': 'region', 'data_type': 'text', 'source_collation': collation}],
        'uda_column_refs': [{'attribute_id': str(attribute_id), 'column_id': str(column_id)}] if refs_present else [],
    })
    # Draft references have been deleted; they must never replace the pin.
    reason = await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE)))
    assert (reason is not None) is refused
    if refused:
        assert 'own column collation' in reason and 'region' in reason


@pytest.mark.asyncio
@pytest.mark.parametrize('discovered', ['custom_ci', '__unknown__', None, 'failed', '__database_default__'])
async def test_bug12476_saved_default_marker_requires_independent_discovery(source_is, monkeypatch, discovered):
    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))

    async def discover(*_args, **_kwargs):
        if discovered == 'failed':
            raise ConnectionError('source catalogue unavailable')
        return {'region': discovered}

    monkeypatch.setattr('shared.source_introspection.discover_column_collations', discover)
    reason = await parity_refusal(
        _bound(dims=['region'], types={'region': 'text'}), _artifact(),
        _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE), {'region': '__database_default__'}),
    )
    assert (reason is None) is (discovered == '__database_default__')


@pytest.fixture
def collation_clock(monkeypatch):
    from shared.cache import result_cache
    from src.routing import cross_connection_parity as parity

    clock = [100.0]
    monkeypatch.setattr(result_cache, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(parity, "_collation_certifications", result_cache.ResultCache(60, 256))
    return clock


@pytest.mark.asyncio
async def test_collation_proof_reloads_after_configured_expiry_and_eviction(monkeypatch, collation_clock):
    """Bug-13651. Catalogue proof reuse follows the replica's configured limits."""
    import sqlglot
    from shared.config import bootstrap
    from src.routing import cross_connection_parity as parity

    monkeypatch.setitem(bootstrap._SNAPSHOT, "query.cache_collation_proof_ttl_seconds", 2)
    monkeypatch.setitem(bootstrap._SNAPSHOT, "query.cache_collation_proof_max_entries", 1)
    parity.configure_collation_cache()
    calls = []

    async def discover(*_args, table, **_kwargs):
        calls.append(table)
        return {"region": "__database_default__"}

    monkeypatch.setattr("shared.source_introspection.discover_column_collations", discover)
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    model = SimpleNamespace(id=uuid.uuid4(), deployed_version_id=uuid.uuid4(), deploy_epoch=1)
    db = SimpleNamespace(info={"tenant_id": "tenant-a"})

    async def certify(name):
        table = SimpleNamespace(id=name, physical_name=f"public.{name}")
        return await parity._certified_collations(source, model, table, sqlglot.to_table(table.physical_name), db)

    expected = await certify("sales")
    assert await certify("sales") == expected
    assert calls == ["sales"]
    collation_clock[0] += 2
    assert await certify("sales") == expected
    await certify("orders")
    assert await certify("sales") == expected
    assert calls == ["sales", "sales", "orders", "sales"]


@pytest.mark.asyncio
async def test_collation_certification_reuses_proof_during_outage_until_expiry(monkeypatch, collation_clock):
    """Bug-12591: warm queries need no catalogue; expired/failed proof refuses."""
    import sqlglot
    from src.routing.cross_connection_parity import _certified_collations

    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    model = SimpleNamespace(id=uuid.uuid4(), deployed_version_id=uuid.uuid4(), deploy_epoch=1)
    table = SimpleNamespace(id=TABLE_ID, physical_name="public.sales")
    db = SimpleNamespace(info={"tenant_id": "tenant-a"})
    calls = []
    unavailable = False

    async def discover(*args, **kwargs):
        calls.append(kwargs["table"])
        if unavailable:
            raise ConnectionError("source unavailable")
        return {"region": "__database_default__"}

    monkeypatch.setattr("shared.source_introspection.discover_column_collations", discover)
    physical = sqlglot.to_table(table.physical_name)
    assert await _certified_collations(source, model, table, physical, db) == {"region": "__database_default__"}
    unavailable = True
    for _ in range(20):
        assert await _certified_collations(source, model, table, physical, db) == {"region": "__database_default__"}
    assert calls == ["sales"]
    collation_clock[0] += 61
    for _ in range(2):
        with pytest.raises(ConnectionError):
            await _certified_collations(source, model, table, physical, db)
    assert calls == ["sales"] * 3  # errors never refresh proof


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["tenant", "project", "model", "version", "epoch", "table", "endpoint", "profile", "credentials"])
async def test_collation_certification_identity_changes_rediscover(monkeypatch, collation_clock, change):
    """Bug-12591: no proof crosses a tenant, deployment, relation or source edit."""
    import sqlglot
    from unittest.mock import AsyncMock
    from src.routing.cross_connection_parity import _certified_collations

    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source.project_id = uuid.uuid4()
    source.encrypted_credentials = b"old encrypted credentials"
    model = SimpleNamespace(id=uuid.uuid4(), deployed_version_id=uuid.uuid4(), deploy_epoch=1)
    table = SimpleNamespace(id=TABLE_ID, physical_name="public.sales")
    db = SimpleNamespace(info={"tenant_id": "tenant-a"})
    discover = AsyncMock(return_value={"region": "__database_default__"})
    monkeypatch.setattr("shared.source_introspection.discover_column_collations", discover)
    await _certified_collations(source, model, table, sqlglot.to_table(table.physical_name), db)
    if change == "tenant":
        db.info["tenant_id"] = "tenant-b"
    elif change == "project":
        source.project_id = uuid.uuid4()
    elif change == "model":
        model.id = uuid.uuid4()
    elif change == "version":
        model.deployed_version_id = uuid.uuid4()
    elif change == "epoch":
        model.deploy_epoch += 1
    elif change == "table":
        table.physical_name = "other.sales"
    elif change == "endpoint":
        source.config = {**source.config, "host": "another-source"}
    elif change == "profile":
        source.config = {**source.config, PROFILE_CONFIG_KEY: {"measured_at": "new"}}
    else:
        source.encrypted_credentials = b"new encrypted credentials"
    discover.return_value = {"region": "custom_ci"}
    assert await _certified_collations(source, model, table, sqlglot.to_table(table.physical_name), db) == {"region": "custom_ci"}
    assert discover.await_count == 2


@pytest.mark.asyncio
async def test_collation_certification_is_bounded_and_missing_tenant_is_not_reused(monkeypatch, collation_clock):
    import sqlglot
    from unittest.mock import AsyncMock
    from src.routing import cross_connection_parity as parity

    discover = AsyncMock(return_value={"region": "__database_default__"})
    monkeypatch.setattr("shared.source_introspection.discover_column_collations", discover)
    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    model = SimpleNamespace(id=uuid.uuid4())
    table = SimpleNamespace(id=TABLE_ID, physical_name="public.sales")
    physical = sqlglot.to_table(table.physical_name)
    for _ in range(2):
        await parity._certified_collations(source, model, table, physical, SimpleNamespace(info={}))
    assert discover.await_count == 2
    assert len(parity._collation_certifications) == 0
    db = SimpleNamespace(info={"tenant_id": "tenant-a"})
    for _ in range(257):
        table.id = uuid.uuid4()
        await parity._certified_collations(source, model, table, physical, db)
    assert len(parity._collation_certifications) == 256


@pytest.mark.asyncio
async def test_a_build_keeps_the_rules_read_before_a_silent_source_stops_answering(monkeypatch, collation_clock):
    """The compile that waits for these rules is bounded, so a silent catalogue costs rules, not the build."""
    import asyncio
    from src.routing import cross_connection_parity as parity

    async def discover(*_args, schema, table, **_kwargs):
        # A name without a schema is left to the reader to resolve, as governed queries do.
        assert schema == (None if table == "answering" else "public")
        if table == "silent":
            await asyncio.Event().wait()
        if table == "failing":
            raise ConnectionError("source unavailable")
        return {"code": "__database_default__"}

    async def endpoint(_db, _model, shape, table_id):
        import sqlglot
        return None, _conn(SOURCE_ID), sqlglot.to_table(shape.tables_by_id[table_id]["physical_name"])

    monkeypatch.setattr("shared.source_introspection.discover_column_collations", discover)
    monkeypatch.setattr(parity, "text_column_source", endpoint)
    monkeypatch.setattr(parity, "get_settings", lambda: SimpleNamespace(GOVERNED_MAINTENANCE_TIMEOUT_SECONDS=0.2))
    names = ("answering", "failing", "silent")
    shape = SimpleNamespace(
        columns_by_id={name: {"model_table_id": name, "column_name": "code"} for name in names},
        tables_by_id={name: {"physical_name": name if name == "answering" else f"public.{name}"} for name in names},
    )
    rules = await parity.source_comparison_rules(
        SimpleNamespace(info={"tenant_id": "tenant-a"}), SimpleNamespace(id=uuid.uuid4()), shape, set(names),
    )
    assert rules == {"answering": "__database_default__", "failing": None, "silent": None}


@pytest.mark.asyncio
async def test_multitable_collation_reads_overlap_and_repeated_queries_skip_catalogue(source_is, monkeypatch, collation_clock):
    """Bug-12591: four cold tables take one concurrent wave, warm checks zero."""
    import asyncio
    from src.routing.cross_connection_parity import own_collation_fields

    source = _conn(SOURCE_ID, CASE_SENSITIVE)
    source_is(source)
    bound = _bound(dims=["region", "country"], types={"region": "text", "country": "text"})
    tables = [SimpleNamespace(id=uuid.uuid4(), source_id=DATA_SOURCE_ID, physical_name=f"public.t{i}") for i in range(4)]
    columns = {
        cid: SimpleNamespace(id=cid, model_table_id=tables[i].id, column_name=name, source_collation="__database_default__")
        for i, (name, cid) in enumerate(COLUMN_IDS.items())
    }
    # Two physical inputs per dimension, as with a calculated attribute.
    for i, name in enumerate(["third", "fourth"], 2):
        cid = uuid.uuid4()
        columns[cid] = SimpleNamespace(id=cid, model_table_id=tables[i].id, column_name=name, source_collation="__database_default__")
        bound.resolved_dimensions.append(SimpleNamespace(name=name, source_column_id=cid))
    from unittest.mock import AsyncMock
    monkeypatch.setattr("src.rewrite.snapshot_graph_resolvers.resolve_all_tables", AsyncMock(return_value=tables))
    monkeypatch.setattr("src.rewrite.snapshot_graph_resolvers.resolve_columns_by_id", AsyncMock(return_value=columns))
    db = _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE))
    db.info = {"tenant_id": "tenant-a"}
    calls = []
    active = 0
    peak = 0
    unavailable = False
    gate = asyncio.Event()

    async def discover(*args, **kwargs):
        nonlocal active, peak
        calls.append(kwargs["table"])
        if unavailable:
            raise ConnectionError("catalogue unavailable")
        active += 1
        peak = max(peak, active)
        if active == 4:
            gate.set()
        await gate.wait()
        active -= 1
        return {col.column_name: "__database_default__" for col in columns.values()}

    monkeypatch.setattr("shared.source_introspection.discover_column_collations", discover)
    fields = ["region", "country", "third", "fourth"]
    assert await asyncio.wait_for(own_collation_fields(bound, fields, db, source), 5) == []
    assert len(calls) == 4 and peak == 4
    unavailable = True
    assert await own_collation_fields(bound, fields, db, source) == []
    assert len(calls) == 4
    collation_clock[0] += 61
    assert await own_collation_fields(bound, fields, db, source) == fields
    assert len(calls) == 8


@pytest.mark.asyncio
async def test_real_collation_certification_cold_and_repeated_query_latency(monkeypatch):
    """Bug-12591, Bug-14416: real catalogue proof needs four cold reads and zero warm reads."""
    import asyncio
    import time
    import asyncpg
    import sqlglot
    from sqlalchemy.engine import make_url
    from shared.cache.result_cache import ResultCache
    from shared.security.credential_crypto import encrypt_json
    from shared import source_introspection
    from src.routing import cross_connection_parity as parity

    from shared.tests.real_pg import require_real_pg_urls

    (database_url,) = require_real_pg_urls("TESSALLITE_VERSIONING_DB_URL")
    url = make_url(database_url)
    creds = {"host": url.host, "port": url.port, "database": url.database,
             "user": url.username, "password": url.password}
    connection = await asyncpg.connect(**creds)
    schema = "certification_" + uuid.uuid4().hex
    await connection.execute(f'CREATE SCHEMA "{schema}"')
    monkeypatch.setattr(parity, "_collation_certifications", ResultCache(60, 256))
    original = source_introspection.discover_column_collations
    calls = []

    async def counted(*args, **kwargs):
        calls.append(kwargs["table"])
        return await original(*args, **kwargs)

    monkeypatch.setattr(source_introspection, "discover_column_collations", counted)
    try:
        for i in range(4):
            await connection.execute(f'CREATE TABLE "{schema}".t{i} (region text)')
        source = SimpleNamespace(id=uuid.uuid4(), project_id=uuid.uuid4(), connection_type="postgresql",
                                 encrypted_credentials=encrypt_json(creds), config={})
        model = SimpleNamespace(id=uuid.uuid4(), deployed_version_id=uuid.uuid4(), deploy_epoch=1)
        tables = [SimpleNamespace(id=uuid.uuid4(), physical_name=f'"{schema}".t{i}') for i in range(4)]
        db = SimpleNamespace(info={"tenant_id": "real-collation-certification"})

        async def certify(table):
            return await parity._certified_collations(source, model, table, sqlglot.to_table(table.physical_name), db)

        start = time.perf_counter()
        assert await asyncio.gather(*(certify(table) for table in tables)) == [{"region": "__database_default__"}] * 4
        cold_ms = (time.perf_counter() - start) * 1000
        assert len(calls) == 4
        start = time.perf_counter()
        for _ in range(20):
            assert await asyncio.gather(*(certify(table) for table in tables)) == [{"region": "__database_default__"}] * 4
        warm_ms = (time.perf_counter() - start) * 1000
        assert len(calls) == 4
        print(f"F6 latency sample: cold four-table query={cold_ms:.3f}ms; 20 warm four-table queries={warm_ms:.3f}ms; catalogue calls=4 cold, 0 warm")
    finally:
        await connection.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("target_results,collation,has_column,refused,data_type,ordinary_text", [
    (CASE_SENSITIVE, "__database_default__", True, False, "text", False),
    (CASE_INSENSITIVE, "__database_default__", True, True, "text", False),
    (CASE_SENSITIVE, "explicit_override", True, True, "text", False),
    (CASE_SENSITIVE, "explicit_override", True, True, "text", True),
    (CASE_SENSITIVE, "__database_default__", False, True, "text", False),
    (CASE_SENSITIVE, "__database_default__", True, True, "__unknown__", False),
])
async def test_unprojected_security_field_uses_its_bound_column_proof(
    source_is, target_results, collation, has_column, refused, data_type, ordinary_text,
):
    """Bug-12146: only the actual pinned RLS backing column can prove parity."""
    from shared.security.predicate_compiler import Principal, compile_row_security
    from src.api._sql_disclosure import consumer_route_reason
    from test_row_security_compiler import _fake_db_with_rules, _make_rule_row_predicate

    source_is(_conn(SOURCE_ID, CASE_SENSITIVE))
    column_id = COLUMN_IDS["region"]
    bound = _bound(dims=["region"], types={"region": "TEXT"}) if ordinary_text else _bound(dims=["year"], types={"year": "INTEGER"})
    bound.model.deployed_version_id = uuid.uuid4()
    bound.model.deploy_epoch = 1
    bound.deployed_shape = SimpleNamespace(
        tables_by_id={str(TABLE_ID): {"id": str(TABLE_ID), "model_id": str(bound.model.id),
            "physical_name": "public.sales", "source_id": str(DATA_SOURCE_ID), "alias": "sales"}},
        columns_by_id={str(column_id): {"id": str(column_id), "model_table_id": str(TABLE_ID),
            "column_name": "region", "data_type": data_type, "source_collation": collation}} if has_column else {},
        join_rows=[], user_defined_attribute_rows=[],
    )
    scope = {"group_id": "fact", "groups": {"fact": {str(TABLE_ID)}}, "dimensions": {
        "security_region": {"families": {str(TABLE_ID)}, "column_name": "region",
            "owners": (("region", "public.sales"),), "owner_table_id": str(TABLE_ID),
            "column_id": str(column_id), "data_type": "text"},
    }}
    rule = _make_rule_row_predicate("region", "security_region", "in('security_region', 'UK')", ["restricted"])
    compiled = await compile_row_security(bound.model.id, Principal("u", roles=frozenset({"restricted"})),
        _fake_db_with_rules([rule]), model_scope=scope)
    reason = await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, target_results)),
        security=compiled)
    assert (reason is not None) is refused
    if refused:
        assert "security_region" not in reason
        assert "UK" not in reason
        if target_results == CASE_INSENSITIVE:
            assert "row-security column's text comparison" in reason
        elif has_column and data_type == "text":
            assert "row-security column's collation could not be proven" in reason
            summary = consumer_route_reason("source", reason, [])
            assert "row-security column collation" in summary
            assert ("text column collation" in summary) is ordinary_text
            assert "public.sales" not in summary and "region" not in summary


@pytest.mark.asyncio
async def test_average_declines_a_missing_source_connection(source_is):
    """Bug-14117: the storing connection's measured AVG does not identify the source."""
    source_is(None)
    bound, measure, kind = _avg_bound("integer")
    target = _conn(TARGET_CONN_ID, PG_AVERAGE)
    reason = await parity_refusal(bound, _artifact(), _TypedDb(target, measure, kind))
    assert reason is not None
    assert "source connection to prove arithmetic" in reason


@pytest.mark.parametrize("sql, kind, served", [
    ("SELECT region, SUM(qty) AS q FROM sales GROUP BY region", "aggregate", True),
    ("SELECT region, SUM(qty) AS q FROM sales WHERE region IN ('a', 'B') GROUP BY region", "aggregate", True),
    ("SELECT region, SUM(qty) AS q FROM sales WHERE year >= 2024 GROUP BY region", "aggregate", True),
    ("SELECT region, SUM(qty) AS q FROM sales GROUP BY region ORDER BY q DESC", "aggregate", True),
    ("SELECT region, SUM(qty) AS q FROM sales GROUP BY region", "pocket", False),
    ("SELECT region, SUM(qty) AS q FROM sales GROUP BY region ORDER BY region", "aggregate", False),
    ("SELECT region, SUM(qty) AS q FROM sales GROUP BY region ORDER BY 1", "aggregate", False),
    ("SELECT region AS r, SUM(qty) AS q FROM sales GROUP BY region ORDER BY q, r", "aggregate", False),
    ("SELECT region, SUM(qty) AS q FROM sales WHERE region > 'b' GROUP BY region", "aggregate", False),
    ("SELECT region, SUM(qty) AS q FROM sales WHERE region BETWEEN 'a' AND 'c' GROUP BY region", "aggregate", False),
    ("SELECT region, MAX(country) AS q FROM sales GROUP BY region", "aggregate", False),
])
async def test_a_different_text_sort_order_matters_only_to_a_query_that_uses_it(source_is, sql, kind, served):
    """Bug-19731: BigQuery and PostgreSQL compare text alike and only sort it differently."""
    source_is(_conn(SOURCE_ID, {**CASE_SENSITIVE, "text_order": "[10, 9, A, B, _x, a, a b, ab, b, e, é]"}))
    bound = _bound(dims=["region"], types={"region": "TEXT", "country": "TEXT", "year": "INTEGER", "qty": "INTEGER"})
    bound.logical_query = parse_sql_to_ir(sql, str(bound.model.id))
    bound.resolved_filters = [
        SimpleNamespace(dimension_name=f.dimension_name, operator=f.operator) for f in bound.logical_query.filters
    ]
    db = _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE), {"region": "__database_default__"})
    reason = await parity_refusal(bound, _artifact(), db, artifact_kind=kind)
    assert reason is None if served else "measured: text)" in reason, reason


async def test_text_that_compares_differently_is_refused_without_a_sort(source_is):
    source_is(_conn(SOURCE_ID, CASE_INSENSITIVE))
    bound = _bound(dims=["region"], types={"region": "TEXT"})
    bound.logical_query = parse_sql_to_ir(
        "SELECT region, SUM(qty) AS q FROM sales GROUP BY region", str(bound.model.id),
    )
    reason = await parity_refusal(bound, _artifact(), _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE)))
    assert reason is not None and "measured: text_equality" in reason


async def test_a_sort_the_query_text_does_not_show_keeps_the_full_text_check(source_is):
    source_is(_conn(SOURCE_ID, {**CASE_SENSITIVE, "text_order": "[other]"}))
    bound = _bound(dims=["region"], types={"region": "TEXT"})
    bound.logical_query = parse_sql_to_ir(
        "SELECT region, SUM(qty) AS q FROM sales GROUP BY region", str(bound.model.id),
    )
    bound.logical_query.order_by = [("region", "asc")]
    db = _Db(_conn(TARGET_CONN_ID, CASE_SENSITIVE), {"region": "__database_default__"})
    assert "measured: text)" in await parity_refusal(bound, _artifact(), db)
