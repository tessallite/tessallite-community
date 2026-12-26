"""
Unit tests for filter column validation in the semantic binder.

Covers:
- Unknown filter columns must raise SemanticBindingError (Bug-452)
- Case-insensitive filter resolution normalises to canonical name
- Measure names in filters are accepted
- Technical passthrough queries still allow unknown filters
- Business-relation complex SQL is blocked because it cannot audit hidden columns
"""
from __future__ import annotations

import types
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest

from src.ir.logical_query import LogicalFilter, LogicalQuery, SemanticBindingError
from src.semantic.binder import bind_query_to_model
from src.parsing.sql_parser import parse_sql_to_ir

_P = "src.semantic.binder"


def _query(
    *,
    dims: list[str],
    measures: list[str],
    filters: list[LogicalFilter] | None = None,
    has_complex_sql: bool = False,
    has_unresolvable_where: bool = False,
) -> LogicalQuery:
    lq = LogicalQuery(
        model_id="model-1",
        protocol="jdbc",
        raw_query="SELECT 1",
        requested_measures=measures,
        requested_dimensions=dims,
        filters=filters or [],
        grain=list(dims),
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="fp",
    )
    lq.has_complex_sql = has_complex_sql
    lq.has_unresolvable_where = has_unresolvable_where
    return lq


def _patches(dimensions, measures, *, project_slug=None):
    """Bug-7979: the model is deployed, so resolve_deployed_shape must return a
    DeployedShape to exercise the fail-closed path. The shape is built from the
    test's fixture data."""
    from src.semantic.snapshot_resolver import DeployedShape

    model = types.SimpleNamespace(
        id="model-1", slug="testmodel", deployed_version_id="v1",
        project=types.SimpleNamespace(slug=project_slug) if project_slug else None,
    )
    # F-003-02: complex-SQL column containment reads the deployed physical
    # column vocabulary. These fixtures use each dimension/measure NAME as its
    # physical column name (the raw SQL references those names directly), so
    # publish them as the model's physical columns; otherwise the new gate would
    # fail closed on an empty vocabulary for the complex-passthrough cases.
    _phys = {
        (getattr(o, "name", "") or "").lower()
        for o in list(dimensions) + list(measures)
    }
    _phys.discard("")
    shape = DeployedShape(
        measures=list(measures),
        dimensions=list(dimensions),
        hidden_column_ids=set(),
        physical_columns_all=set(_phys),
        physical_columns_visible=set(_phys),
        hierarchy_rows=[],
    )
    stack = ExitStack()
    stack.enter_context(patch(f"{_P}._load_model", new=AsyncMock(return_value=model)))
    stack.enter_context(patch(f"{_P}.resolve_deployed_shape", new=AsyncMock(return_value=shape)))
    return stack


def _dim(name: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=f"d-{name}", name=name,
        source_column_id=f"col-{name}", user_defined_attribute_id=None,
    )


def _meas(name: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        id=f"m-{name}", name=name,
        default_agg="sum", is_additive=True,
        source_column_id=f"col-{name}", user_defined_attribute_id=None,
        measure_type="standard", expression=None, calc_agg_mode=None,
        semi_additive_behavior=None, variant_kind=None,
        variant_of_measure_id=None,
    )


async def test_unknown_filter_column_raises():
    filters = [LogicalFilter("nonexistent_col", "eq", "X")]
    with _patches([_dim("city_name")], [_meas("revenue")]):
        with pytest.raises(SemanticBindingError, match="Unknown filter column.*nonexistent_col"):
            await bind_query_to_model(
                _query(dims=["city_name"], measures=["revenue"], filters=filters),
                AsyncMock(),
            )


async def test_case_insensitive_filter_resolves():
    filters = [LogicalFilter("Account_Type", "eq", "Credit")]
    with _patches([_dim("city_name"), _dim("account_type")], [_meas("revenue")]):
        bound = await bind_query_to_model(
            _query(dims=["city_name"], measures=["revenue"], filters=filters),
            AsyncMock(),
        )
    assert len(bound.resolved_filters) == 1
    assert bound.resolved_filters[0].dimension_name == "account_type"


async def test_case_insensitive_measure_in_select_resolves():
    # F-003-06: SELECT-list measure binding must fold case like the filter
    # path. ``SUM(REVENUE)`` against a model measure ``revenue`` must bind to
    # the canonical measure, not raise Unknown column.
    with _patches([_dim("region")], [_meas("revenue")]):
        bound = await bind_query_to_model(
            _query(dims=[], measures=["REVENUE"]),
            AsyncMock(),
        )
    assert len(bound.resolved_measures) == 1
    assert bound.resolved_measures[0].name == "revenue"


async def test_case_insensitive_dimension_in_select_resolves():
    # F-003-06: SELECT-list dimension binding folds case too.
    with _patches([_dim("region")], [_meas("revenue")]):
        bound = await bind_query_to_model(
            _query(dims=["REGION"], measures=["revenue"]),
            AsyncMock(),
        )
    assert len(bound.resolved_dimensions) == 1
    assert bound.resolved_dimensions[0].name == "region"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sql,field_kind,field_name",
    [
        ("SELECT customer_name AS private_name FROM testmodel", "dimension", "customer_name"),
        ("SELECT SUM(salary) AS private_total FROM testmodel", "measure", "salary"),
        ("SELECT SUM(salary) * 2 AS private_total FROM testmodel", "measure", "salary"),
    ],
)
async def test_aliased_result_binds_underlying_field_identity(sql, field_kind, field_name):
    """Bug-10410: output aliases and arithmetic retain the source field's ID."""
    dimension, measure = _dim("customer_name"), _meas("salary")
    with _patches([dimension], [measure]):
        bound = await bind_query_to_model(parse_sql_to_ir(sql, "model-1"), AsyncMock())
    fields = bound.resolved_dimensions if field_kind == "dimension" else bound.resolved_measures
    assert [field.name for field in fields] == [field_name]
    assert [field.id for field in fields] == [dimension.id if field_kind == "dimension" else measure.id]


async def test_exact_match_preferred():
    filters = [LogicalFilter("city_name", "eq", "Cairo")]
    with _patches([_dim("city_name")], [_meas("revenue")]):
        bound = await bind_query_to_model(
            _query(dims=["city_name"], measures=["revenue"], filters=filters),
            AsyncMock(),
        )
    assert bound.resolved_filters[0].dimension_name == "city_name"


async def test_measure_name_in_filter_accepted():
    filters = [LogicalFilter("revenue", "gt", 100)]
    with _patches([_dim("city_name")], [_meas("revenue")]):
        bound = await bind_query_to_model(
            _query(dims=["city_name"], measures=["revenue"], filters=filters),
            AsyncMock(),
        )
    assert len(bound.resolved_filters) == 1
    assert bound.resolved_filters[0].dimension_name == "revenue"


async def test_technical_complex_sql_allows_unknown_filter():
    filters = [LogicalFilter("unknown_col", "eq", "X")]
    with _patches([_dim("city_name")], []):
        bound = await bind_query_to_model(
            _query(dims=[], measures=[], filters=filters, has_complex_sql=True),
            AsyncMock(),
            include_hidden=True,
        )
    assert len(bound.resolved_filters) == 1
    assert bound.resolved_filters[0].dimension_name == "unknown_col"


async def test_business_complex_sql_accepted_as_passthrough():
    """Complex SQL on business view is allowed (passthrough with table-name
    substitution).  The binder skips dimension/measure resolution and sets
    has_passthrough_expressions=True so the rewriter preserves the raw SQL."""
    with _patches([_dim("city_name")], []):
        bound = await bind_query_to_model(
            _query(dims=[], measures=[], has_complex_sql=True),
            AsyncMock(),
        )
    assert bound.has_passthrough_expressions is True


async def test_unresolvable_where_raises_on_unknown_extracted_filter():
    """F-003-12: unresolvable WHERE is not a reason to keep a typo filter."""
    filters = [LogicalFilter("unknown_col", "eq", "X")]
    with _patches([_dim("city_name")], [_meas("revenue")]):
        with pytest.raises(SemanticBindingError, match="Unknown filter column"):
            await bind_query_to_model(
                _query(dims=["city_name"], measures=["revenue"],
                       filters=filters, has_unresolvable_where=True),
                AsyncMock(),
            )


async def test_mixed_valid_invalid_filters_raises_on_invalid():
    filters = [
        LogicalFilter("city_name", "eq", "Cairo"),
        LogicalFilter("Channel_type", "eq", "CC"),
    ]
    with _patches([_dim("city_name"), _dim("account_type")], [_meas("revenue")]):
        with pytest.raises(SemanticBindingError, match="Channel_type"):
            await bind_query_to_model(
                _query(dims=["city_name"], measures=["revenue"], filters=filters),
                AsyncMock(),
            )


async def test_unknown_from_table_raises():
    """Shape #70: a FROM clause referencing a table that is not the model slug,
    display name, or a persona-suffixed name is rejected here rather than being
    forwarded to the source DB with silent table substitution."""
    q = _query(dims=["city_name"], measures=["revenue"])
    q.from_tables = ["does_not_exist"]
    q.raw_query = "SELECT city_name, SUM(revenue) FROM does_not_exist GROUP BY city_name"
    with _patches([_dim("city_name")], [_meas("revenue")]):
        with pytest.raises(SemanticBindingError, match="Unknown table.*does_not_exist"):
            await bind_query_to_model(q, AsyncMock())


@pytest.mark.parametrize("source", [
    "testmodel", "public.testmodel", "reports.testmodel", "tenant.reports.testmodel",
    "different_project.testmodel", "different_tenant.reports.testmodel",
    '"Reports".testmodel', '"reports.testmodel"',
])
async def test_model_relation_binds_in_its_published_namespace(source):
    """Bug-13636 / Bug-17701."""
    sql = f"SELECT city_name, SUM(revenue) FROM {source} GROUP BY city_name"
    q = parse_sql_to_ir(sql, "model-1")
    db = AsyncMock()
    db.info = {"tenant_id": "tenant"}
    with _patches([_dim("city_name")], [_meas("revenue")], project_slug="reports"):
        if source.startswith(("different_", '"')):
            with pytest.raises(SemanticBindingError, match="namespace|Unknown table"):
                await bind_query_to_model(q, db)
        else:
            bound = await bind_query_to_model(q, db)
            assert [d.name for d in bound.resolved_dimensions] == ["city_name"]
            assert [m.name for m in bound.resolved_measures] == ["revenue"]


# ---------------------------------------------------------------------------
# Bug-5488: dimensions referenced ONLY inside a function-wrapped / OR-compound
# WHERE predicate must be collected so the source rewriter loads their physical
# columns and joins their tables (otherwise the bare semantic name leaks to the
# source DB and it raises "column does not exist").
# ---------------------------------------------------------------------------

def _where_query(raw_sql: str) -> LogicalQuery:
    """A LogicalQuery carrying a real raw WHERE clause and the unresolvable
    flag, but NO extracted LogicalFilters (mirrors what the parser produces for
    a function-wrapped or OR-compound predicate)."""
    lq = LogicalQuery(
        model_id="model-1",
        protocol="jdbc",
        raw_query=raw_sql,
        requested_measures=[],
        requested_dimensions=["payment_reference"],
        filters=[],
        grain=["payment_reference"],
        order_by=[],
        limit=None,
        offset=None,
        query_fingerprint="fp",
    )
    lq.has_unresolvable_where = True
    lq.from_tables = ["testmodel"]
    return lq


async def test_function_wrapped_where_dim_collected():
    """A dimension referenced only inside ``UPPER(TRIM(col))`` in an unresolvable
    WHERE is collected into ``where_referenced_dimensions`` even though it
    produces no LogicalFilter and is absent from SELECT/ORDER BY."""
    raw = (
        "SELECT payment_reference FROM testmodel "
        "WHERE UPPER(TRIM(payment_method)) <> UPPER(TRIM(payment_method_code)) "
        "LIMIT 1"
    )
    dims = [_dim("payment_reference"), _dim("payment_method"), _dim("payment_method_code")]
    with _patches(dims, [_meas("revenue")]):
        bound = await bind_query_to_model(_where_query(raw), AsyncMock())
    # Both function-wrapped columns are collected; the SELECT column is not the
    # concern of this set but is harmless if present.
    assert "payment_method" in bound.where_referenced_dimensions
    assert "payment_method_code" in bound.where_referenced_dimensions


async def test_f003_02_function_wrapped_unknown_column_raises():
    """F-003-02: UPPER(typo_col) must name the unknown column at bind time."""
    raw = "SELECT payment_reference FROM testmodel WHERE UPPER(typo_col) = 'X'"
    dims = [_dim("payment_reference")]
    with _patches(dims, [_meas("revenue")]):
        with pytest.raises(SemanticBindingError, match="Unknown column: 'typo_col'"):
            await bind_query_to_model(_where_query(raw), AsyncMock())


async def test_or_compound_where_dim_collected():
    """Both branches of an OR-compound predicate are walked, so a dimension that
    appears only inside the function-wrapped branch is still collected."""
    raw = (
        "SELECT payment_reference FROM testmodel "
        "WHERE payment_method = 'CARD' "
        "OR UPPER(TRIM(payment_method)) <> UPPER(TRIM(payment_method_code)) "
        "LIMIT 1"
    )
    dims = [_dim("payment_reference"), _dim("payment_method"), _dim("payment_method_code")]
    with _patches(dims, [_meas("revenue")]):
        bound = await bind_query_to_model(_where_query(raw), AsyncMock())
    assert "payment_method_code" in bound.where_referenced_dimensions


async def test_where_collection_canonicalises_case():
    """A WHERE column typed in a different case resolves to the canonical model
    dimension name (case-insensitive), not the raw typed token."""
    raw = (
        "SELECT payment_reference FROM testmodel "
        "WHERE UPPER(PAYMENT_METHOD_CODE) = 'CARD' LIMIT 1"
    )
    dims = [_dim("payment_reference"), _dim("payment_method_code")]
    with _patches(dims, [_meas("revenue")]):
        bound = await bind_query_to_model(_where_query(raw), AsyncMock())
    assert "payment_method_code" in bound.where_referenced_dimensions
    assert "PAYMENT_METHOD_CODE" not in bound.where_referenced_dimensions


async def test_where_collection_ignores_non_model_tokens():
    """F-003-02: unknown WHERE identifiers fail closed (no silent skip)."""
    raw = (
        "SELECT payment_reference FROM testmodel "
        "WHERE UPPER(payment_method_code) = 'CARD' "
        "AND LENGTH(not_a_model_column) > 0 LIMIT 1"
    )
    dims = [_dim("payment_reference"), _dim("payment_method_code")]
    with _patches(dims, [_meas("revenue")]):
        with pytest.raises(SemanticBindingError, match="Unknown column: 'not_a_model_column'"):
            await bind_query_to_model(_where_query(raw), AsyncMock())


async def test_where_collection_ignores_literals_when_columns_are_modelled():
    """Literals inside a function-wrapped WHERE are not captured as dimensions."""
    raw = (
        "SELECT payment_reference FROM testmodel "
        "WHERE UPPER(payment_method_code) = 'CARD' "
        "AND LENGTH(payment_reference) > 0 LIMIT 1"
    )
    dims = [_dim("payment_reference"), _dim("payment_method_code")]
    with _patches(dims, [_meas("revenue")]):
        bound = await bind_query_to_model(_where_query(raw), AsyncMock())
    assert bound.where_referenced_dimensions == {"payment_method_code", "payment_reference"}


async def test_where_collection_empty_for_resolvable_where():
    """When the WHERE is fully representable (no unresolvable flag), the set
    stays empty — the resolvable path already covers it via resolved_filters,
    so this fix is a strict no-op there."""
    filters = [LogicalFilter("payment_method_code", "eq", "CARD")]
    q = _query(
        dims=["payment_reference"], measures=["revenue"],
        filters=filters, has_unresolvable_where=False,
    )
    dims = [_dim("payment_reference"), _dim("payment_method_code")]
    with _patches(dims, [_meas("revenue")]):
        bound = await bind_query_to_model(q, AsyncMock())
    assert bound.where_referenced_dimensions == set()


async def test_subquery_wrapper_where_dim_collected():
    """Bug-457 / Codex-finding shape: when the unresolvable WHERE lives inside a
    subquery wrapper (``SELECT col FROM (SELECT * FROM model WHERE ...) q``), the
    collector must unwrap the wrapper using sqlglot's ``from_`` key (NOT
    ``from``) and walk the inner SELECT's WHERE, mirroring the rewriter's own
    subquery-WHERE extraction in source_sql. Otherwise the fallback is dead and
    a WHERE-only dimension still leaks."""
    raw = (
        "SELECT payment_reference FROM "
        "(SELECT * FROM testmodel "
        " WHERE UPPER(TRIM(payment_method)) <> UPPER(TRIM(payment_method_code))) q "
        "LIMIT 1"
    )
    dims = [_dim("payment_reference"), _dim("payment_method"), _dim("payment_method_code")]
    with _patches(dims, [_meas("revenue")]):
        bound = await bind_query_to_model(_where_query(raw), AsyncMock())
    assert "payment_method" in bound.where_referenced_dimensions
    assert "payment_method_code" in bound.where_referenced_dimensions


async def test_where_collection_excludes_measure_only_in_where():
    """Deep-review scope guard (Bug-5488): a MEASURE referenced only inside the
    WHERE is deliberately NOT collected — the source rewriter's filter backfill
    loads dimensions only and ``_get_phys_expr`` resolves a measure only when it
    is in resolved/order measures, so adding a filter-only measure name to
    ``filter_dim_names`` could not be satisfied. Only dimensions are collected."""
    raw = (
        "SELECT payment_reference FROM testmodel "
        "WHERE UPPER(payment_method_code) = 'CARD' AND revenue > 0 LIMIT 1"
    )
    dims = [_dim("payment_reference"), _dim("payment_method_code")]
    with _patches(dims, [_meas("revenue")]):
        bound = await bind_query_to_model(_where_query(raw), AsyncMock())
    assert bound.where_referenced_dimensions == {"payment_method_code"}
    assert "revenue" not in bound.where_referenced_dimensions


async def test_where_collection_empty_for_complex_passthrough():
    """Complex passthrough queries skip semantic resolution and go to source
    raw, so no WHERE column collection happens for them."""
    raw = "SELECT payment_reference FROM testmodel WHERE UPPER(payment_method_code) = 'CARD'"
    q = _where_query(raw)
    q.has_complex_sql = True
    dims = [_dim("payment_reference"), _dim("payment_method_code")]
    with _patches(dims, [_meas("revenue")]):
        bound = await bind_query_to_model(q, AsyncMock())
    assert bound.where_referenced_dimensions == set()


@pytest.mark.parametrize("source", ["NoSuchTable", "OtherModel"])
@pytest.mark.parametrize("quoted", [False, True])
async def test_unresolved_relation_stops_before_execution(source, quoted):
    table = f'"{source}"' if quoted else source
    query = parse_sql_to_ir(
        f'SELECT SUM("Sales") AS "Total" FROM {table}', "model-1", protocol="jdbc",
    )
    assert query.from_tables == [source]
    execute = AsyncMock()
    with _patches([], [_meas("Sales")]):
        with pytest.raises(SemanticBindingError, match=f"Unknown table.*{source}"):
            bound = await bind_query_to_model(query, AsyncMock())
            await execute(bound)
    execute.assert_not_awaited()


@pytest.mark.parametrize('source', ['UnknownTable', 'OtherModel', 'testmodel'])
@pytest.mark.parametrize('filtered', [False, True])
async def test_sql_filter_and_measure_relations_bind_before_execution(source, filtered):
    where = ' WHERE "Region" = \'West\'' if filtered else ''
    query = parse_sql_to_ir(
        f'SELECT SUM("Sales") AS "Value" FROM "{source}"{where}', 'model-1',
    )
    execute = AsyncMock()
    with _patches([_dim('Region')], [_meas('Sales')]):
        if source == 'testmodel':
            bound = await bind_query_to_model(query, AsyncMock())
            assert bound.model.slug == source
            assert [measure.name for measure in bound.resolved_measures] == ['Sales']
            if filtered:
                assert [(f.dimension_name, f.operator, f.value) for f in bound.resolved_filters] == [('Region', 'eq', 'West')]
        else:
            with pytest.raises(SemanticBindingError, match=f'Unknown table.*{source}'):
                await execute(await bind_query_to_model(query, AsyncMock()))
    execute.assert_not_awaited()
