"""Semantic drill-through builder tests (Phase 4.1).

Tests the semantic_builder module: SQL shape, hierarchy resolution,
cursor pagination, and drill-options discovery.  All DB access is
mocked via a fake AsyncSession.
"""
from __future__ import annotations

import types
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from shared.auth.middleware import CurrentUser, get_current_user
from src.api.drill_routes import _DrillScope, router
from src.drill.semantic_builder import (
    DrillProjection,
    DrillSemanticError,
    _clamp_limit,
    _measure_value_table_id_live,
    _resolve_effective_source_table,
    _resolve_intrinsic_source_table,
    build_drill_sql,
    resolve_drill_options,
)
from src.parsing.sql_parser import parse_sql_to_ir

pytestmark = pytest.mark.real_snapshot_resolver

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _uuid():
    return uuid.uuid4()


def _measure(model_id=None, name="amount", default_agg="SUM", source_column_id=None):
    return types.SimpleNamespace(
        id=_uuid(),
        model_id=model_id or _uuid(),
        name=name,
        default_agg=default_agg,
        # Curation resolution reads source_column_id to find the intrinsic
        # source table; None keeps the fake DB's execute order unchanged.
        source_column_id=source_column_id,
        user_defined_attribute_id=None,
    )


def _uda_measure(model_id=None, name="amount", default_agg="SUM", uda_id=None):
    return types.SimpleNamespace(
        id=_uuid(),
        model_id=model_id or _uuid(),
        name=name,
        default_agg=default_agg,
        source_column_id=None,
        user_defined_attribute_id=uda_id or _uuid(),
    )


def _model(slug="modely"):
    return types.SimpleNamespace(
        id=_uuid(),
        project_id=_uuid(),
        slug=slug,
        deployed_version_id=None,
        deploy_epoch=0,
        data_epoch=0,
    )


def _dimension(model_id, name, display_name=None, uda_id=None, col_id=None):
    return types.SimpleNamespace(
        id=_uuid(),
        model_id=model_id,
        name=name,
        display_name=display_name or name,
        user_defined_attribute_id=uda_id,
        source_column_id=col_id,
    )


def _hierarchy(hier_id, model_id, name="date_hierarchy"):
    return types.SimpleNamespace(id=hier_id, model_id=model_id, name=name)


def _level(hier_id, ordinal, name, key_attr_id, source="user_defined_attribute"):
    return types.SimpleNamespace(
        hierarchy_id=hier_id,
        ordinal=ordinal,
        name=name,
        key_attribute_id=key_attr_id,
        key_attribute_source=source,
    )


class FakeScalars:
    def __init__(self, items):
        self._items = items

    def all(self):
        return self._items

    def first(self):
        return self._items[0] if self._items else None


class FakeResult:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return FakeScalars(self._items)

    def scalar_one_or_none(self):
        return self._items[0] if self._items else None

    def all(self):
        return self._items


def _make_db(*, get_map=None, execute_results=None):
    """Build a fake AsyncSession with configurable get() and execute() responses."""
    db = AsyncMock()
    _get_map = get_map or {}

    async def fake_get(cls, pk):
        return _get_map.get((cls.__name__, pk))

    db.get = AsyncMock(side_effect=fake_get)

    pending_results = list(execute_results or [])

    async def fake_execute(statement):
        # The existing ordered scenarios describe curation queries. The
        # scoped point reads now answer from the same rows as their former
        # get_map entries without shifting those curation results.
        descriptions = getattr(statement, "column_descriptions", ())
        entity = descriptions[0].get("entity") if descriptions else None
        if entity is not None and entity.__name__ in (
            "ModelTable", "ModelColumn", "UserDefinedAttribute",
        ) and ":id_1" in str(statement) and ":model_id_1" in str(statement):
            row_id = statement.compile().params["id_1"]
            row = _get_map.get((entity.__name__, row_id))
            return FakeResult([row] if row is not None else [])
        return FakeResult(pending_results.pop(0) if pending_results else [])

    db.execute = AsyncMock(side_effect=fake_execute)

    return db


# With no column set and no model default the builder reads the model
# definition (measures, dimensions, tables, columns, joins, user-defined
# attributes) to list the fallback columns. These six empty reads stand for a
# model the ordered fake does not describe: no fallback column.
_NO_MODEL_ROWS = [[], [], [], [], [], []]


async def test_live_drill_references_resolve_only_in_the_measure_model():
    """Bug-13426 / Bug-8989: foreign stored table, column and UDA ids act missing."""
    from sqlalchemy import insert
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from shared.db.models import ModelColumn, ModelTable, UserDefinedAttribute

    model_id, foreign_model_id = _uuid(), _uuid()
    own_table, foreign_table = _uuid(), _uuid()
    own_col, foreign_col = _uuid(), _uuid()
    own_uda, foreign_uda = _uuid(), _uuid()
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            for entity in (ModelTable, ModelColumn, UserDefinedAttribute):
                await conn.run_sync(entity.__table__.create)
            for table_id, owner in ((own_table, model_id), (foreign_table, foreign_model_id)):
                await conn.execute(insert(ModelTable).values(
                    id=table_id, model_id=owner, source_id=_uuid(),
                    table_type="fact", physical_name="source.orders", alias="orders",
                    display_name="Orders",
                ))
            for column_id, table_id in ((own_col, own_table), (foreign_col, foreign_table)):
                await conn.execute(insert(ModelColumn).values(
                    id=column_id, model_table_id=table_id,
                    column_name="amount", data_type="numeric",
                ))
            for attribute_id, owner, table_id in (
                (own_uda, model_id, own_table),
                (foreign_uda, foreign_model_id, foreign_table),
            ):
                await conn.execute(insert(UserDefinedAttribute).values(
                    id=attribute_id, model_id=owner, table_id=table_id,
                    name="amount", expression='"amount" * 2', output_data_type="numeric",
                ))
        async with async_sessionmaker(engine)() as db:
            measure = types.SimpleNamespace(
                model_id=model_id, source_column_id=foreign_col,
                user_defined_attribute_id=None,
            )
            assert await _resolve_effective_source_table(
                db, measure, types.SimpleNamespace(source_table_id=foreign_table)
            ) is None
            assert (await _resolve_effective_source_table(
                db, measure, types.SimpleNamespace(source_table_id=own_table)
            )).id == own_table
            assert await _resolve_intrinsic_source_table(db, measure) is None
            assert await _measure_value_table_id_live(db, measure) is None
            measure.source_column_id = own_col
            assert (await _resolve_intrinsic_source_table(db, measure)).id == own_table
            measure.source_column_id = None
            measure.user_defined_attribute_id = foreign_uda
            assert await _resolve_intrinsic_source_table(db, measure) is None
            measure.user_defined_attribute_id = own_uda
            assert (await _resolve_effective_source_table(db, measure, None)).id == own_table
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# _clamp_limit
# ---------------------------------------------------------------------------


def test_clamp_limit():
    assert _clamp_limit(None) == 1000
    assert _clamp_limit(0) == 1000
    assert _clamp_limit(-5) == 1000
    assert _clamp_limit(500) == 500
    assert _clamp_limit(99_999) == 10_000


# ---------------------------------------------------------------------------
# resolve_drill_options — no hierarchy
# ---------------------------------------------------------------------------


async def test_drill_options_returns_empty_when_no_hierarchy():
    model_id = _uuid()
    measure = _measure(model_id=model_id)
    dim = _dimension(model_id, "country", uda_id=None, col_id=_uuid())

    db = _make_db(
        get_map={("Measure", measure.id): measure},
        execute_results=[
            [dim],       # _load_dimensions_by_name
            [],          # _find_drillable_hierarchies → levels query (no levels)
        ],
    )
    result = await resolve_drill_options(
        measure_id=measure.id,
        grouping_levels=[{"column": "country", "value": "US"}],
        db=db,
    )
    assert result == []


async def test_drill_options_measure_not_found():
    db = _make_db()
    with pytest.raises(DrillSemanticError) as exc:
        await resolve_drill_options(
            measure_id=_uuid(),
            grouping_levels=[{"column": "x"}],
            db=db,
        )
    assert exc.value.error_code == "MEASURE_NOT_FOUND"


# ---------------------------------------------------------------------------
# build_drill_sql — hierarchy drill-down
# ---------------------------------------------------------------------------


async def test_build_drill_sql_hierarchy_drill_down():
    """Year dimension in a date hierarchy → drills to month."""
    model_id = _uuid()
    hier_id = _uuid()
    year_uda_id = _uuid()
    month_uda_id = _uuid()

    measure = _measure(model_id=model_id, name="amount", default_agg="SUM")
    model = _model(slug="modely")
    year_dim = _dimension(model_id, "business_date_year", uda_id=year_uda_id)
    month_dim = _dimension(model_id, "business_date_month", display_name="Month", uda_id=month_uda_id)

    year_level = _level(hier_id, 0, "Year", year_uda_id)
    month_level = _level(hier_id, 1, "Month", month_uda_id)
    hier = _hierarchy(hier_id, model_id, "business_date")

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
        },
        execute_results=[
            [],                         # _load_curation → no DrillThroughSet
            [year_dim],                 # _load_dimensions_by_name
            [year_level],               # HierarchyLevel.where(key_attribute_id.in_)
            [hier],                     # HierarchyDefinition.where(id.in_)
            [year_level, month_level],  # all levels by hierarchy
            [month_dim],               # _resolve_level_dimension for next level
        ],
    )

    (
        sql,
        model_id_str,
        cursor_spec,
        limit,
        drill_dim,
        drill_mode,
        path,
        drillable,
        fact_table,
        source_join_path,
    ) = (
        await build_drill_sql(
            measure_id=measure.id,
            hierarchy_id=None,
            grouping_levels=[{"column": "business_date_year", "value": 2025}],
            cursor=None,
            limit=100,
            db=db,
        )
    )
    assert source_join_path == []

    assert drill_mode == "hierarchy"
    assert drill_dim is not None
    assert drill_dim.name == "business_date_month"
    assert '"business_date_month"' in sql
    assert 'FROM "modely"' in sql
    assert '"business_date_year" = 2025' in sql
    assert "GROUP BY" in sql
    assert cursor_spec.stable is True
    assert limit == 100
    assert len(drillable) == 1
    assert drillable[0].hierarchy_name == "business_date"


def _drill_down_db(model_id, hier_id):
    """Staged fake DB matching test_build_drill_sql_hierarchy_drill_down."""
    year_uda_id = _uuid()
    month_uda_id = _uuid()
    measure = _measure(model_id=model_id, name="amount", default_agg="SUM")
    model = _model(slug="modely")
    year_dim = _dimension(model_id, "business_date_year", uda_id=year_uda_id)
    month_dim = _dimension(model_id, "business_date_month", display_name="Month", uda_id=month_uda_id)
    year_level = _level(hier_id, 0, "Year", year_uda_id)
    month_level = _level(hier_id, 1, "Month", month_uda_id)
    hier = _hierarchy(hier_id, model_id, "business_date")
    db = _make_db(
        get_map={("Measure", measure.id): measure, ("Model", model_id): model},
        execute_results=[
            [],                          # _load_curation
            [year_dim],                  # _load_dimensions_by_name
            [year_level],                # HierarchyLevel.where(key_attribute_id.in_)
            [hier],                      # HierarchyDefinition.where(id.in_)
            [year_level, month_level],   # all levels by hierarchy
            [month_dim],                 # _resolve_level_dimension next level
        ],
    )
    return db, measure


@pytest.mark.parametrize("endpoint", ["drill-options", "drill-through"])
@pytest.mark.parametrize(("predicate", "reason"), [
    ({}, "requires a value"),
    ({"op": "neq"}, "requires a value"),
    ({"op": "between", "value": [None, 2025]}, "null bounds"),
    ({"op": "between", "value": [2020, None]}, "null bounds"),
    ({"op": "in", "value": [None]}, "null members"),
    ({"op": "in", "value": [2025, None]}, "null members"),
    ({"op": "is_null", "value": 0}, "does not accept an operand"),
    ({"op": "is_not_null", "value": []}, "does not accept an operand"),
    ({"op": "is_null", "value": {}}, "does not accept an operand"),
    ({"op": "between", "value": [0, 2025]}, None),
    ({"op": "in", "value": [0, 2025]}, None),
    ({"op": "is_null"}, None),
    ({"op": "is_not_null", "value": None}, None),
])
async def test_drill_endpoints_validate_null_operands(endpoint, predicate, reason):
    db, model, measure_id, hierarchy_id = _deployed_hierarchy()
    scope = _DrillScope(
        model=model, persona=None,
        hierarchy_ids={str(hierarchy_id)},
        dimension_names=frozenset({"year", "month"}),
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        user_id="drill-reader", tenant_id="test-tenant", email="drill@example.com", role="member",
    )

    async def tenant_db(_tenant_id):
        yield db

    execute = AsyncMock(return_value=types.SimpleNamespace(
        rows=[], columns=["month", "amount"], route_type="source",
        execution_ms=1, bytes_processed=0,
    ))
    with (
        patch("src.api.drill_routes.get_tenant_db", tenant_db),
        patch("src.api.drill_routes._resolve_drill_scope", new=AsyncMock(return_value=scope)),
        patch("src.api.drill_routes._handle_explain", new=AsyncMock()),
        patch("src.api.drill_routes._handle_execute", new=execute),
    ):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/measures/{measure_id}/{endpoint}", json={
                "grouping_levels": [{"column": "year", **predicate}],
            })

    if reason is None:
        assert response.status_code == 200, response.text
        if endpoint == "drill-options":
            assert [item["hierarchy_id"] for item in response.json()["hierarchies"]] == [str(hierarchy_id)]
        else:
            assert response.json()["drill_mode"] == "hierarchy"
            execute.assert_awaited_once()
        return

    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert detail["error_code"] == "DrillThroughBadOperand"
    assert reason in detail["detail"]
    if predicate.get("op") in {"in", "between"}:
        assert "is_null" in detail["detail"]
    execute.assert_not_awaited()


# Bug-6277: an explicit hierarchy_id that is not drillable from the current
# cell must fail loudly (HIERARCHY_NOT_DRILLABLE), never silently fall through
# to leaf detail mode returning a different product than requested.
async def test_build_drill_sql_non_drillable_hierarchy_id_raises():
    model_id = _uuid()
    hier_id = _uuid()
    db, measure = _drill_down_db(model_id, hier_id)
    with pytest.raises(DrillSemanticError) as exc:
        await build_drill_sql(
            measure_id=measure.id,
            hierarchy_id=_uuid(),  # not the drillable hierarchy
            grouping_levels=[{"column": "business_date_year", "value": 2025}],
            limit=100,
            db=db,
        )
    assert exc.value.error_code == "HIERARCHY_NOT_DRILLABLE"


# Bug-6274 [SECURITY]: the persona allow-list filters the drillable set before
# selection, so an explicitly-requested but non-allowed hierarchy cannot drill.
async def test_build_drill_sql_allow_list_blocks_non_allowed_hierarchy():
    model_id = _uuid()
    hier_id = _uuid()
    db, measure = _drill_down_db(model_id, hier_id)
    with pytest.raises(DrillSemanticError) as exc:
        await build_drill_sql(
            measure_id=measure.id,
            hierarchy_id=hier_id,                       # the real drillable hierarchy
            grouping_levels=[{"column": "business_date_year", "value": 2025}],
            limit=100,
            db=db,
            allowed_hierarchy_ids={str(_uuid())},        # but persona forbids it
        )
    assert exc.value.error_code == "HIERARCHY_NOT_DRILLABLE"


async def test_build_drill_sql_allow_list_permits_allowed_hierarchy():
    # Guard against over-block: an allowed hierarchy still drills.
    model_id = _uuid()
    hier_id = _uuid()
    db, measure = _drill_down_db(model_id, hier_id)
    _sql, _mid, _off, _lim, drill_dim, drill_mode, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "business_date_year", "value": 2025}],
        limit=100,
        db=db,
        allowed_hierarchy_ids={str(hier_id)},
    )
    assert drill_mode == "hierarchy"
    assert drill_dim is not None


async def test_bound_empty_hierarchy_verdict_refuses_drill_without_changing_legacy_empty_allowlist():
    model_id, hier_id = _uuid(), _uuid()
    db, measure = _drill_down_db(model_id, hier_id)
    with pytest.raises(DrillSemanticError) as refused:
        await build_drill_sql(
            measure_id=measure.id, hierarchy_id=hier_id,
            grouping_levels=[{"column": "business_date_year", "value": 2025}],
            db=db, allowed_hierarchy_ids=set(),
            empty_hierarchy_allowlist_is_unrestricted=False,
        )
    assert refused.value.error_code == "HIERARCHY_NOT_DRILLABLE"
    db, measure = _drill_down_db(model_id, hier_id)
    result = await build_drill_sql(
        measure_id=measure.id, hierarchy_id=hier_id,
        grouping_levels=[{"column": "business_date_year", "value": 2025}],
        db=db, allowed_hierarchy_ids=set(),
    )
    assert result[5] == "hierarchy"


async def test_drill_cursor_cannot_be_reused_after_home_or_operand_group_changes():
    model_id, hier_id = _uuid(), _uuid()
    contexts = [
        {"fact_group_id": "group-a", "model_fact_groups": {"operand": "group-a"}},
        {"fact_group_id": "group-b", "model_fact_groups": {"operand": "group-a"}},
        {"fact_group_id": "group-a", "model_fact_groups": {"operand": "group-b"}},
    ]
    # Keep the same declared measure and level identities across page requests.
    db, measure = _drill_down_db(model_id, hier_id)
    from shared.db.models import Model
    model = await db.get(Model, model_id)
    result = await build_drill_sql(measure_id=measure.id, hierarchy_id=hier_id,
        grouping_levels=[{"column": "business_date_year", "value": 2025}],
        db=db, request_context=contexts[0])
    spec = result[2]
    cursor = spec.encode({"business_date_month": "January"})
    for changed in contexts:
        db, _ = _drill_down_db(model_id, hier_id)
        db.get.side_effect = lambda cls, pk: measure if cls.__name__ == "Measure" else model
        if changed == contexts[0]:
            same = await build_drill_sql(measure_id=measure.id, hierarchy_id=hier_id,
                grouping_levels=[{"column": "business_date_year", "value": 2025}],
                db=db, cursor=cursor, request_context=changed)
            assert same[2].scope_digest == spec.scope_digest
            continue
        with pytest.raises(DrillSemanticError) as refused:
            await build_drill_sql(measure_id=measure.id, hierarchy_id=hier_id,
                grouping_levels=[{"column": "business_date_year", "value": 2025}],
                db=db, cursor=cursor, request_context=changed)
        assert refused.value.error_code == "STALE_CURSOR"


# ---------------------------------------------------------------------------
# build_drill_sql — leaf level (no further drill)
# ---------------------------------------------------------------------------


async def test_build_drill_sql_leaf_level():
    """Dimension at leaf of hierarchy (or no hierarchy) → leaf mode."""
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="amount", default_agg="SUM")
    model = _model(slug="modely")
    day_dim = _dimension(model_id, "business_date", uda_id=None, col_id=_uuid())

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
        },
        execute_results=[
            [],         # _load_curation → no DrillThroughSet
            [day_dim],  # _load_dimensions_by_name
            [],         # HierarchyLevel.where → no levels (leaf/no hierarchy)
        ],
    )

    (
        sql,
        model_id_str,
        cursor_spec,
        limit,
        drill_dim,
        drill_mode,
        path,
        drillable,
        fact_table,
        source_join_path,
    ) = (
        await build_drill_sql(
            measure_id=measure.id,
            hierarchy_id=None,
            grouping_levels=[{"column": "business_date", "value": "2025-03-15"}],
            cursor=None,
            limit=50,
            db=db,
        )
    )
    assert source_join_path == []

    # F-019-02: leaf mode returns the *contributing detail rows*, not a
    # restated aggregate. The projection is the cell's grouping dimension(s);
    # the measure is NOT rolled up and there is no GROUP BY.
    assert drill_mode == "leaf"
    assert drill_dim is None
    assert '"business_date"' in sql
    assert 'SUM("amount")' not in sql       # not aggregated
    assert '"amount"' in sql                # raw measure column projected
    assert 'FROM "modely"' in sql
    assert "GROUP BY" not in sql
    assert "ORDER BY" in sql                # F-019-04: deterministic pagination
    # Bug-1108: the leaf ORDER BY must be a TOTAL order, not just the constant
    # cell coordinate. With no PK-backed dimension the widest deterministic key
    # is the full projection, so the measure value must appear in ORDER BY
    # after the (constant) leaf dimension.
    order_clause = sql[sql.index("ORDER BY"):sql.index("LIMIT")]
    assert '"business_date"' in order_clause
    assert '"amount"' in order_clause       # measure tie-breaker -> total order
    assert len(drillable) == 0


# ---------------------------------------------------------------------------
# build_drill_sql — COUNT_DISTINCT aggregation
# ---------------------------------------------------------------------------


async def test_build_drill_sql_count_distinct_hierarchy_step():
    """An explicit distinct-count choice survives the hierarchy step-down."""
    model_id = _uuid()
    hier_id = _uuid()
    year_uda = _uuid()
    month_uda = _uuid()
    measure = _measure(model_id=model_id, name="customer_id", default_agg="COUNT")
    model = _model(slug="modely")
    year_dim = _dimension(model_id, "year", uda_id=year_uda)
    month_dim = _dimension(model_id, "month", display_name="Month", uda_id=month_uda)
    year_lvl = _level(hier_id, 0, "Year", year_uda)
    month_lvl = _level(hier_id, 1, "Month", month_uda)
    hier = _hierarchy(hier_id, model_id, "date_hierarchy")

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
        },
        execute_results=[
            [],                       # _load_curation
            [year_dim],               # _load_dimensions_by_name
            [year_lvl],               # HierarchyLevel matching key_attr
            [hier],                   # HierarchyDefinition
            [year_lvl, month_lvl],    # all levels ordered
            [month_dim],              # _resolve_level_dimension
        ],
    )

    sql, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "year", "value": 2025}],
        override_agg="count_distinct",
        cursor=None,
        limit=None,
        db=db,
    )

    assert 'COUNT(DISTINCT "customer_id")' in sql


# ---------------------------------------------------------------------------
# build_drill_sql — string value escaping
# ---------------------------------------------------------------------------


async def test_build_drill_sql_string_value_escaping():
    model_id = _uuid()
    measure = _measure(model_id=model_id)
    model = _model(slug="modely")
    dim = _dimension(model_id, "name", col_id=_uuid())

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
        },
        execute_results=[[], [dim], []],
    )

    sql, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "name", "value": "O'Brien"}],
        cursor=None,
        limit=None,
        db=db,
    )

    assert "O''Brien" in sql


# ---------------------------------------------------------------------------
# build_drill_sql — NULL value filter
# ---------------------------------------------------------------------------


async def test_build_drill_sql_null_value():
    model_id = _uuid()
    measure = _measure(model_id=model_id)
    model = _model(slug="modely")
    dim = _dimension(model_id, "region", col_id=_uuid())

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
        },
        execute_results=[[], [dim], []],
    )

    sql, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": None}],
        cursor=None,
        limit=None,
        db=db,
    )

    assert '"region" IS NULL' in sql


# ---------------------------------------------------------------------------
# build_drill_sql — cursor pagination
# ---------------------------------------------------------------------------


async def test_build_drill_sql_uses_keyset_not_offset_on_first_page():
    model_id = _uuid()
    measure = _measure(model_id=model_id)
    model = _model(slug="modely")
    dim = _dimension(model_id, "region", col_id=_uuid())

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
        },
        execute_results=[[], [dim], []],
    )

    sql, _, cursor_spec, limit, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "US"}],
        cursor=None,
        limit=100,
        db=db,
    )

    assert cursor_spec.stable is False  # no PK-backed dimension in this fixture
    assert "OFFSET" not in sql
    assert "LIMIT 101" in sql  # effective_limit + 1


# ---------------------------------------------------------------------------
# build_drill_sql — measure not found
# ---------------------------------------------------------------------------


async def test_build_drill_sql_measure_not_found():
    db = _make_db()
    with pytest.raises(DrillSemanticError) as exc:
        await build_drill_sql(
            measure_id=_uuid(),
            hierarchy_id=None,
            grouping_levels=[{"column": "x"}],
            cursor=None,
            limit=None,
            db=db,
        )
    assert exc.value.error_code == "MEASURE_NOT_FOUND"


# ---------------------------------------------------------------------------
# build_drill_sql — model not found
# ---------------------------------------------------------------------------


async def test_build_drill_sql_model_not_found():
    model_id = _uuid()
    measure = _measure(model_id=model_id)
    db = _make_db(get_map={("Measure", measure.id): measure})

    with pytest.raises(DrillSemanticError) as exc:
        await build_drill_sql(
            measure_id=measure.id,
            hierarchy_id=None,
            grouping_levels=[],
            cursor=None,
            limit=None,
            db=db,
        )
    assert exc.value.error_code == "MODEL_NOT_FOUND"


# ---------------------------------------------------------------------------
# Drill SQL always targets the semantic model.
# ---------------------------------------------------------------------------


async def test_sql_shape_always_uses_model_slug():
    """Every drill SQL must reference the model slug, not a physical table."""
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="revenue", default_agg="AVG")
    model = _model(slug="my_model")
    dim = _dimension(model_id, "category", col_id=_uuid())

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
        },
        execute_results=[[], [dim], []],
    )

    sql, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "category", "value": "Electronics"}],
        cursor=None,
        limit=10,
        db=db,
    )

    # Leaf detail mode (F-019-02): the cell's dimension is projected as a
    # detail row; the measure is not aggregated. The invariant under test is
    # that the SQL references the model slug, never a physical table.
    assert 'FROM "my_model"' in sql
    assert '"category"' in sql
    assert "public." not in sql
    assert "payment_transaction" not in sql


# ---------------------------------------------------------------------------
# build_drill_sql — deepest level selection (Year+Month → drill Month→Day)
# ---------------------------------------------------------------------------


async def test_build_drill_sql_deepest_level_selected():
    """When grouping_levels contain Year AND Month from the same hierarchy,
    the drill must pick Month→Day (deepest), not Year→Month (shallowest)."""
    model_id = _uuid()
    hier_id = _uuid()
    year_uda = _uuid()
    month_uda = _uuid()
    day_uda = _uuid()

    measure = _measure(model_id=model_id, name="amount", default_agg="SUM")
    model = _model(slug="modely")
    year_dim = _dimension(model_id, "year", uda_id=year_uda)
    month_dim = _dimension(model_id, "month", uda_id=month_uda)
    day_dim = _dimension(model_id, "day", display_name="Day", uda_id=day_uda)

    year_lvl = _level(hier_id, 0, "Year", year_uda)
    month_lvl = _level(hier_id, 1, "Month", month_uda)
    day_lvl = _level(hier_id, 2, "Day", day_uda)
    hier = _hierarchy(hier_id, model_id, "date_hierarchy")

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
        },
        execute_results=[
            [],                                         # _load_curation
            [year_dim, month_dim],                      # _load_dimensions_by_name
            [year_lvl, month_lvl],                      # HierarchyLevel matching key_attr
            [hier],                                     # HierarchyDefinition
            [year_lvl, month_lvl, day_lvl],             # all levels ordered
            [month_dim],                                # _resolve_level_dimension (Year→Month)
            [day_dim],                                  # _resolve_level_dimension (Month→Day)
        ],
    )

    sql, _, _, _, drill_dim, drill_mode, _, drillable, _ft, _join_path = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=hier_id,
        grouping_levels=[
            {"column": "year", "value": 2025},
            {"column": "month", "value": 3},
        ],
        cursor=None,
        limit=100,
        db=db,
    )

    assert drill_mode == "hierarchy"
    assert drill_dim is not None
    assert drill_dim.name == "day", (
        f"Expected drill to Day but got {drill_dim.name} — "
        "deepest level not selected"
    )
    assert '"day"' in sql
    assert "GROUP BY" in sql


# ---------------------------------------------------------------------------
# build_drill_sql — boolean value handling
# ---------------------------------------------------------------------------


async def test_build_drill_sql_boolean_values():
    """Boolean grouping level values produce TRUE/FALSE literals."""
    model_id = _uuid()
    measure = _measure(model_id=model_id)
    model = _model(slug="modely")
    dim = _dimension(model_id, "is_active", col_id=_uuid())

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
        },
        execute_results=[[], [dim], []],
    )

    sql_true, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "is_active", "value": True}],
        cursor=None,
        limit=None,
        db=db,
    )
    assert '"is_active" = TRUE' in sql_true

    db2 = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
        },
        execute_results=[[], [dim], []],
    )
    sql_false, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "is_active", "value": False}],
        cursor=None,
        limit=None,
        db=db2,
    )
    assert '"is_active" = FALSE' in sql_false


# ===========================================================================
# B16 — curation wiring, leaf detail mode, filters, pagination, bound params
# ===========================================================================


def _drill_set(*, source_table_id=None, detail_columns=None,
               joined_dimension_ids=None, row_limit_override=None,
               source_join_path=None):
    return types.SimpleNamespace(
        id=_uuid(),
        source_table_id=source_table_id,
        detail_columns=detail_columns,
        joined_dimension_ids=joined_dimension_ids,
        row_limit_override=row_limit_override,
        source_join_path=source_join_path,
    )


def _model_table(physical_name="orders"):
    return types.SimpleNamespace(id=_uuid(), physical_name=physical_name)


# --- F-019-01: detail-column projection (hidden column absent) --------------


async def test_curation_detail_columns_replace_default_projection():
    """A curated detail-column set drives the leaf projection. A column the
    modeller did NOT curate (e.g. a PII column) is absent from the SQL."""
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="amount", source_column_id=_uuid())
    model = _model(slug="modely")
    table = _model_table("orders")
    # The detail columns resolve to two dimension names; "ssn" is deliberately
    # not in the curated set, so it must not appear in the projection.
    order_col, region_col = _uuid(), _uuid()
    ds = _drill_set(detail_columns=[str(order_col), str(region_col)])

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
            ("ModelColumn", measure.source_column_id): types.SimpleNamespace(
                model_table_id=table.id
            ),
            ("ModelTable", table.id): table,
        },
        execute_results=[
            [ds],                          # _load_curation → DrillThroughSet
            [(order_col, "order_id"), (region_col, "region")],  # detail_columns → dims
            [],                            # PK tie-breaker → none (Bug-1108)
            [_dimension(model_id, "region", col_id=_uuid())],  # _load_dimensions_by_name
            [],                            # no hierarchy levels
        ],
    )

    sql, *_rest = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "EMEA"}],
        cursor=None,
        limit=None,
        db=db,
    )
    fact_table = _rest[-2]

    assert '"order_id"' in sql
    assert '"region"' in sql
    assert "ssn" not in sql              # hidden / un-curated column absent
    assert 'SUM("amount")' not in sql    # leaf detail, no aggregation
    assert fact_table == "orders"        # transparency field populated


# --- 5261: unprojectable detail columns raise, not silently dropped ---------


async def test_unprojectable_detail_column_raises_not_silently_dropped():
    """A detail_column with no Dimension over it must raise
    DRILL_DETAIL_COLUMN_NOT_PROJECTABLE rather than being silently omitted
    from the projection (5261)."""
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="amount", source_column_id=_uuid())
    model = _model(slug="modely")
    table = _model_table("orders")
    # Three detail columns, but only two resolve to dimensions — the third
    # is a physical column with no Dimension (e.g. an internal audit column).
    order_col, region_col, audit_col = _uuid(), _uuid(), _uuid()
    ds = _drill_set(detail_columns=[str(order_col), str(region_col), str(audit_col)])

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
            ("ModelColumn", measure.source_column_id): types.SimpleNamespace(
                model_table_id=table.id
            ),
            ("ModelTable", table.id): table,
        },
        execute_results=[
            [ds],                          # _load_curation -> DrillThroughSet
            [(order_col, "order_id"), (region_col, "region")],  # 2 of 3 resolved
        ],
    )

    with pytest.raises(DrillSemanticError) as exc:
        await build_drill_sql(
            measure_id=measure.id,
            hierarchy_id=None,
            grouping_levels=[{"column": "region", "value": "EMEA"}],
            cursor=None,
            limit=None,
            db=db,
        )

    assert exc.value.error_code == "DRILL_DETAIL_COLUMN_NOT_PROJECTABLE"
    assert "1 drill-through detail column" in str(exc.value)


async def test_a_column_with_two_dimensions_cannot_hide_one_with_none():
    """The count is per column: two dimensions over one detail column do not
    make up for a detail column with no dimension (Bug-7283)."""
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="amount", source_column_id=_uuid())
    model = _model(slug="modely")
    table = _model_table("orders")
    region_col, audit_col = _uuid(), _uuid()
    ds = _drill_set(detail_columns=[str(region_col), str(audit_col)])
    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
            ("ModelColumn", measure.source_column_id): types.SimpleNamespace(
                model_table_id=table.id
            ),
            ("ModelTable", table.id): table,
        },
        execute_results=[
            [ds],
            [(region_col, "region"), (region_col, "sales_region")],
        ],
    )

    with pytest.raises(DrillSemanticError) as exc:
        await build_drill_sql(
            measure_id=measure.id, hierarchy_id=None,
            grouping_levels=[{"column": "region", "value": "EMEA"}],
            cursor=None, limit=None, db=db,
        )

    assert exc.value.error_code == "DRILL_DETAIL_COLUMN_NOT_PROJECTABLE"


async def test_all_detail_columns_projectable_no_error():
    """When every detail column resolves to a dimension, no error is raised
    (regression guard for 5261)."""
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="amount", source_column_id=_uuid())
    model = _model(slug="modely")
    table = _model_table("orders")
    order_col, region_col = _uuid(), _uuid()
    ds = _drill_set(detail_columns=[str(order_col), str(region_col)])

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
            ("ModelColumn", measure.source_column_id): types.SimpleNamespace(
                model_table_id=table.id
            ),
            ("ModelTable", table.id): table,
        },
        execute_results=[
            [ds],                          # _load_curation -> DrillThroughSet
            [(order_col, "order_id"), (region_col, "region")],  # all 2 resolved
            [],                            # PK tie-breaker -> none
            [_dimension(model_id, "region", col_id=_uuid())],  # _load_dimensions_by_name
            [],                            # no hierarchy levels
        ],
    )

    # Should not raise
    sql, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "EMEA"}],
        cursor=None,
        limit=None,
        db=db,
    )
    assert '"order_id"' in sql
    assert '"region"' in sql


# --- F-019-01: joined dimensions appended -----------------------------------


async def test_curation_joined_dimension_added_to_projection():
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="amount", source_column_id=_uuid())
    model = _model(slug="modely")
    table = _model_table("orders")
    order_col = _uuid()
    ds = _drill_set(
        detail_columns=[str(order_col)],
        joined_dimension_ids=[str(_uuid())],
    )
    customer_table = _model_table("customers")
    customer_column = types.SimpleNamespace(id=_uuid(), model_table_id=customer_table.id)
    customer_dimension = _dimension(model_id, "customer__name", col_id=customer_column.id)
    amount_column = types.SimpleNamespace(id=measure.source_column_id, model_table_id=table.id)
    lookup_join = types.SimpleNamespace(left_table_id=table.id, right_table_id=customer_table.id,
                                       cardinality="many_to_one", join_type="left")

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
            ("ModelColumn", measure.source_column_id): types.SimpleNamespace(
                model_table_id=table.id
            ),
            ("ModelTable", table.id): table,
        },
        execute_results=[
            [ds],                       # _load_curation
            [(order_col, "order_id")],  # detail_columns → dims
            ["customer__name"],         # joined_dimension_ids → dim names
            [],                         # PK tie-breaker → none (Bug-1108)
            [_dimension(model_id, "region", col_id=_uuid())],  # _load_dimensions_by_name
            [],                         # no hierarchy levels
            [measure], [customer_dimension], [table, customer_table],
            [amount_column, customer_column], [lookup_join], [],  # live path proof metadata
        ],
    )

    sql, *rest = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "EMEA"}],
        cursor=None,
        limit=None,
        db=db,
    )

    assert '"order_id"' in sql
    assert '"customer__name"' in sql     # joined dim label present


# --- F-019-01: row-limit override honoured ----------------------------------


async def test_curation_row_limit_override_used_as_default():
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="amount", source_column_id=_uuid())
    model = _model(slug="modely")
    table = _model_table("orders")
    ds = _drill_set(row_limit_override=250)

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
            ("ModelColumn", measure.source_column_id): types.SimpleNamespace(
                model_table_id=table.id
            ),
            ("ModelTable", table.id): table,
        },
        execute_results=[
            [ds],   # _load_curation (no detail / joined columns)
            [],     # PK tie-breaker → none (Bug-1108)
            *_NO_MODEL_ROWS,  # the model read for the fallback columns
            [_dimension(model_id, "region", col_id=_uuid())],  # _load_dimensions_by_name
            [],     # no hierarchy levels
        ],
    )

    sql, _, _, effective_limit, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "EMEA"}],
        cursor=None,
        limit=None,            # no request limit → curated override applies
        db=db,
    )

    assert effective_limit == 250
    assert "LIMIT 251" in sql  # effective + 1


async def test_request_limit_overrides_curated_override():
    """An explicit request limit beats the curated override."""
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="amount", source_column_id=_uuid())
    model = _model(slug="modely")
    table = _model_table("orders")
    ds = _drill_set(row_limit_override=250)

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
            ("ModelColumn", measure.source_column_id): types.SimpleNamespace(
                model_table_id=table.id
            ),
            ("ModelTable", table.id): table,
        },
        execute_results=[
            [ds],
            [],   # PK tie-breaker → none (Bug-1108)
            *_NO_MODEL_ROWS,  # the model read for the fallback columns
            [_dimension(model_id, "region", col_id=_uuid())],
            [],
        ],
    )

    _, _, _, effective_limit, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "EMEA"}],
        cursor=None,
        limit=50,
        db=db,
    )
    assert effective_limit == 50


async def test_source_table_override_join_path_is_emitted_for_runtime_rewrite():
    # F-019-01: a source-table override reached by a NON-expanding (many-to-one)
    # join does NOT multiply the measure, so it is honoured and the join path is
    # emitted for runtime rewrite. (The expanding case is rejected — see
    # test_expanding_source_override_multiplying_measure_is_rejected.)
    model_id = _uuid()
    fact_table_id = _uuid()
    override_table_id = _uuid()
    source_col_id = _uuid()
    join_id = _uuid()
    measure = _measure(
        model_id=model_id, name="amount", source_column_id=source_col_id,
    )
    model = _model(slug="modely")
    fact_table = types.SimpleNamespace(id=fact_table_id, physical_name="orders")
    override_table = types.SimpleNamespace(id=override_table_id, physical_name="order_lines")
    ds = _drill_set(
        source_table_id=override_table_id,
        source_join_path=[str(join_id)],
    )
    # many_to_one traversed FROM the fact table (fact=many, override=one): a
    # lookup that does not duplicate the fact measure.
    safe_join = types.SimpleNamespace(
        id=join_id,
        left_table_id=fact_table_id,
        right_table_id=override_table_id,
        join_type="many_to_one",
    )

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
            ("ModelTable", override_table_id): override_table,
            ("ModelTable", fact_table_id): fact_table,
            ("ModelColumn", source_col_id): types.SimpleNamespace(
                model_table_id=fact_table_id
            ),
        },
        execute_results=[
            [ds],           # _load_curation -> DrillThroughSet
            [],             # tiebreaker
            *_NO_MODEL_ROWS,  # the model read for the fallback columns (the set names no column)
            [safe_join],    # F-019-01 cardinality: resolve path joins (live)
            [_dimension(model_id, "region", col_id=_uuid())],
            [],
        ],
    )

    sql, *rest = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "EMEA"}],
        cursor=None,
        limit=None,
        db=db,
    )

    source_join_path = rest[-1]
    assert "tessallite_drill_join_path" not in sql
    assert source_join_path == [str(join_id)]


async def test_expanding_source_override_multiplying_measure_is_rejected():
    """F-019-01 (CRITICAL): a finer-grained source override reached by a
    one-to-many join would repeat the parent fact measure on every child row,
    so summing the projected measure multiplies the clicked cell. The builder
    must refuse the configuration with a coded error rather than return a
    non-reconciling detail set."""
    model_id = _uuid()
    fact_table_id = _uuid()
    override_table_id = _uuid()
    source_col_id = _uuid()
    join_id = _uuid()
    measure = _measure(
        model_id=model_id, name="amount", source_column_id=source_col_id,
    )
    model = _model(slug="modely")
    fact_table = types.SimpleNamespace(id=fact_table_id, physical_name="orders")
    override_table = types.SimpleNamespace(id=override_table_id, physical_name="order_lines")
    ds = _drill_set(
        source_table_id=override_table_id,
        source_join_path=[str(join_id)],
    )
    # one_to_many traversed FROM the fact table (fact=one, order_lines=many):
    # each line repeats the order's amount -> SUM multiplies.
    expanding_join = types.SimpleNamespace(
        id=join_id,
        left_table_id=fact_table_id,
        right_table_id=override_table_id,
        join_type="one_to_many",
    )

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
            ("ModelTable", override_table_id): override_table,
            ("ModelTable", fact_table_id): fact_table,
            ("ModelColumn", source_col_id): types.SimpleNamespace(
                model_table_id=fact_table_id
            ),
        },
        execute_results=[
            [ds],               # _load_curation -> DrillThroughSet
            [],                 # tiebreaker
            *_NO_MODEL_ROWS,  # the model read for the fallback columns (the set names no column)
            [expanding_join],   # F-019-01 cardinality: resolve path joins (live)
        ],
    )

    with pytest.raises(DrillSemanticError) as exc:
        await build_drill_sql(
            measure_id=measure.id,
            hierarchy_id=None,
            grouping_levels=[{"column": "region", "value": "EMEA"}],
            cursor=None,
            limit=None,
            db=db,
        )
    assert exc.value.error_code == "DRILL_EXPANDING_OVERRIDE_MULTIPLIES_MEASURE"


async def test_unresolvable_join_path_is_rejected():
    """Opus-R1-F2: a saved source_join_path with stale/garbage join IDs that
    don't resolve has unknowable cardinality. The guard rejects rather than
    accepting an unknowable path (fail toward rejection, not wrong numbers)."""
    model_id = _uuid()
    fact_table_id = _uuid()
    override_table_id = _uuid()
    source_col_id = _uuid()
    stale_join_id = _uuid()  # no join row for this ID exists
    measure = _measure(
        model_id=model_id, name="amount", source_column_id=source_col_id,
    )
    model = _model(slug="modely")
    fact_table = types.SimpleNamespace(id=fact_table_id, physical_name="orders")
    override_table = types.SimpleNamespace(id=override_table_id, physical_name="order_lines")
    ds = _drill_set(
        source_table_id=override_table_id,
        source_join_path=[str(stale_join_id)],
    )

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
            ("ModelTable", override_table_id): override_table,
            ("ModelTable", fact_table_id): fact_table,
            ("ModelColumn", source_col_id): types.SimpleNamespace(
                model_table_id=fact_table_id
            ),
        },
        execute_results=[
            [ds],   # _load_curation -> DrillThroughSet
            [],     # tiebreaker
            *_NO_MODEL_ROWS,  # the model read for the fallback columns (the set names no column)
            [],     # F-019-01 cardinality: resolve path joins (empty: stale ID)
        ],
    )

    with pytest.raises(DrillSemanticError) as exc:
        await build_drill_sql(
            measure_id=measure.id,
            hierarchy_id=None,
            grouping_levels=[{"column": "region", "value": "EMEA"}],
            cursor=None,
            limit=None,
            db=db,
        )
    assert exc.value.error_code == "DRILL_JOIN_PATH_UNRESOLVABLE"


async def test_expanding_override_with_measure_on_leaf_table_is_allowed():
    """F-019-01: the expanding-override guard fires only when the measure's
    value column lives on the COARSER (fact) table. When the measure column is
    physically on the override (leaf) table itself, each leaf row carries its
    own detail value and the sum reconciles — so it is allowed."""
    model_id = _uuid()
    fact_table_id = _uuid()
    override_table_id = _uuid()
    source_col_id = _uuid()
    join_id = _uuid()
    # Measure's value column lives on the OVERRIDE (leaf) table.
    measure = _measure(
        model_id=model_id, name="line_amount", source_column_id=source_col_id,
    )
    model = _model(slug="modely")
    fact_table = types.SimpleNamespace(id=fact_table_id, physical_name="orders")
    override_table = types.SimpleNamespace(id=override_table_id, physical_name="order_lines")
    ds = _drill_set(
        source_table_id=override_table_id,
        source_join_path=[str(join_id)],
    )
    expanding_join = types.SimpleNamespace(
        id=join_id,
        left_table_id=fact_table_id,
        right_table_id=override_table_id,
        join_type="one_to_many",
    )

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
            ("ModelTable", override_table_id): override_table,
            ("ModelTable", fact_table_id): fact_table,
            # Measure column is on the override (leaf) table.
            ("ModelColumn", source_col_id): types.SimpleNamespace(
                model_table_id=override_table_id
            ),
        },
        execute_results=[
            [ds],           # _load_curation -> DrillThroughSet
            [],             # tiebreaker
            *_NO_MODEL_ROWS,  # the model read for the fallback columns (the set names no column)
            [_dimension(model_id, "region", col_id=_uuid())],
            [],
        ],
    )

    # No _resolve_path_joins_live call happens because the measure column is on
    # the override table (guard short-circuits before the cardinality query), so
    # the build succeeds and emits the join path.
    sql, *rest = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "EMEA"}],
        cursor=None,
        limit=None,
        db=db,
    )
    assert rest[-1] == [str(join_id)]


async def test_source_table_override_without_join_path_is_rejected():
    model_id = _uuid()
    fact_table_id = _uuid()
    override_table_id = _uuid()
    source_col_id = _uuid()
    measure = _measure(
        model_id=model_id, name="amount", source_column_id=source_col_id,
    )
    model = _model(slug="modely")
    fact_table = types.SimpleNamespace(id=fact_table_id, physical_name="orders")
    override_table = types.SimpleNamespace(id=override_table_id, physical_name="order_lines")
    ds = _drill_set(source_table_id=override_table_id)

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
            ("ModelTable", override_table_id): override_table,
            ("ModelTable", fact_table_id): fact_table,
            ("ModelColumn", source_col_id): types.SimpleNamespace(
                model_table_id=fact_table_id
            ),
        },
        execute_results=[[ds], [], *_NO_MODEL_ROWS],
    )

    with pytest.raises(DrillSemanticError) as exc:
        await build_drill_sql(
            measure_id=measure.id,
            hierarchy_id=None,
            grouping_levels=[{"column": "region", "value": "EMEA"}],
            cursor=None,
            limit=None,
            db=db,
        )

    assert exc.value.error_code == "DRILL_JOIN_PATH_REQUIRED"


async def test_uda_source_table_override_without_join_path_is_rejected():
    model_id = _uuid()
    fact_table_id = _uuid()
    override_table_id = _uuid()
    uda_id = _uuid()
    measure = _uda_measure(model_id=model_id, name="amount", uda_id=uda_id)
    model = _model(slug="modely")
    fact_table = types.SimpleNamespace(id=fact_table_id, physical_name="orders")
    override_table = types.SimpleNamespace(id=override_table_id, physical_name="order_lines")
    uda = types.SimpleNamespace(id=uda_id, table_id=fact_table_id)
    ds = _drill_set(source_table_id=override_table_id)

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
            ("ModelTable", override_table_id): override_table,
            ("ModelTable", fact_table_id): fact_table,
            ("UserDefinedAttribute", uda_id): uda,
        },
        execute_results=[[ds], [], *_NO_MODEL_ROWS],
    )

    with pytest.raises(DrillSemanticError) as exc:
        await build_drill_sql(
            measure_id=measure.id,
            hierarchy_id=None,
            grouping_levels=[{"column": "region", "value": "EMEA"}],
            cursor=None,
            limit=None,
            db=db,
        )

    assert exc.value.error_code == "DRILL_JOIN_PATH_REQUIRED"


# --- F-019-03: filters (slicer context) reach the WHERE ---------------------


async def test_filters_reach_where_clause():
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="amount")
    model = _model(slug="modely")
    dim = _dimension(model_id, "region", col_id=_uuid())

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
        },
        execute_results=[[], [dim], []],
    )

    sql, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "EMEA"}],
        filters=[{"column": "status", "op": "eq", "value": "completed"}],
        cursor=None,
        limit=None,
        db=db,
    )

    # Both the cell coordinate and the slicer filter must be present, ANDed.
    assert '"region" = \'EMEA\'' in sql
    assert '"status" = \'completed\'' in sql


# --- F-019-04: deterministic ORDER BY ---------------------------------------


async def test_order_by_present_for_pagination_stability():
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="amount")
    model = _model(slug="modely")
    dim = _dimension(model_id, "region", col_id=_uuid())

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
        },
        execute_results=[[], [dim], []],
    )

    sql, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "EMEA"}],
        cursor=None,
        limit=None,
        db=db,
    )

    assert "ORDER BY" in sql
    # ORDER BY must precede LIMIT so the keyset boundary and result order agree.
    assert sql.index("ORDER BY") < sql.index("LIMIT")


async def test_leaf_order_by_is_total_order_not_constant_only():
    """Bug-1108: leaf ORDER BY must not be the constant cell coordinate only.

    The cell dimension value is constant across every contributing row, so an
    ORDER BY over it alone is not a total order and continuation pages can
    skip/duplicate on engines with non-stable scan order. The emitted ORDER BY
    must carry a tie-breaker tail (the un-aggregated measure value) so each row
    has a distinct ordering position.
    """
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="amount")
    model = _model(slug="modely")
    dim = _dimension(model_id, "account_type", col_id=_uuid())

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
        },
        execute_results=[[], [dim], []],   # no DrillThroughSet, no source table
    )

    sql, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "account_type", "value": "WALLET"}],
        cursor=None,
        limit=None,
        db=db,
    )

    order_clause = sql[sql.index("ORDER BY"):sql.index("LIMIT")]
    # The constant cell coordinate is the lead key...
    assert '"account_type"' in order_clause
    # ...but it is NOT the whole key: the measure value follows it as a
    # deterministic tie-breaker, so the sort is a total order.
    assert '"amount"' in order_clause
    assert order_clause.index('"account_type"') < order_clause.index('"amount"')


async def test_leaf_order_does_not_restore_an_unprojected_pk_dimension():
    """Bug-11209: a projectable key omitted from detail columns stays absent."""
    model_id = _uuid()
    src_col_id = _uuid()
    table_id = _uuid()
    measure = _measure(
        model_id=model_id, name="amount", source_column_id=src_col_id,
    )
    model = _model(slug="modely")
    dim = _dimension(model_id, "account_type", col_id=_uuid())
    # measure.source_column_id -> ModelColumn -> ModelTable resolves the
    # effective source table; the PK-dimension query then returns "txn_id".
    src_col = types.SimpleNamespace(id=src_col_id, model_table_id=table_id)
    src_table = types.SimpleNamespace(id=table_id, physical_name="demo.payment")

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
            ("ModelColumn", src_col_id): src_col,
            ("ModelTable", table_id): src_table,
        },
        execute_results=[
            [],            # _load_curation -> no DrillThroughSet
            [(src_col_id, "txn_id_col", "txn_id")],
            # _resolve_pk_tiebreaker_dims -> complete PK tuple
            *_NO_MODEL_ROWS,  # the model read for the fallback columns
            [dim],         # _load_dimensions_by_name
            [],            # HierarchyLevel.where -> leaf
        ],
    )

    sql, _, spec, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "account_type", "value": "WALLET"}],
        cursor=None,
        limit=None,
        db=db,
    )

    # The existing no-key fallback keeps curation and withholds continuation.
    assert '"txn_id"' not in sql
    assert spec.stable is False
    order_clause = sql[sql.index("ORDER BY"):sql.index("LIMIT")]
    assert '"account_type"' in order_clause
    assert '"amount"' in order_clause


async def test_live_composite_pk_uses_full_tuple_for_repeated_first_component():
    """R1 HIGH: a composite PK prefix is not unique; continuation must compare
    the second component when adjacent rows repeat the first component."""
    model_id = _uuid()
    src_col_id = _uuid()
    table_id = _uuid()
    pk_a_id = _uuid()
    pk_b_id = _uuid()
    measure = _measure(
        model_id=model_id, name="amount", source_column_id=src_col_id,
    )
    model = _model(slug="modely")
    grouping_dim = _dimension(model_id, "account_type", col_id=_uuid())
    src_col = types.SimpleNamespace(id=src_col_id, model_table_id=table_id)
    src_table = types.SimpleNamespace(id=table_id, physical_name="demo.payment")

    curated = _drill_set(detail_columns=[str(pk_a_id), str(pk_b_id)])

    def make_db():
        return _make_db(
            get_map={
                ("Measure", measure.id): measure,
                ("Model", model_id): model,
                ("ModelColumn", src_col_id): src_col,
                ("ModelTable", table_id): src_table,
            },
            execute_results=[
                [curated],
                [(pk_a_id, "line_key"), (pk_b_id, "tenant_key")],
                [
                    (pk_a_id, "line_id", "line_key"),
                    (pk_b_id, "tenant_id", "tenant_key"),
                ],
                [grouping_dim],
                [],
            ],
        )

    first_sql, _, spec, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "account_type", "value": "WALLET"}],
        cursor=None,
        limit=2,
        db=make_db(),
    )
    assert spec.stable is True
    first_order = first_sql[first_sql.index("ORDER BY"):first_sql.index("LIMIT")]
    assert first_order.index('"line_key"') < first_order.index('"tenant_key"')

    token = spec.encode({
        "account_type": "WALLET",
        "amount": 10,
        "line_key": 7,
        "tenant_key": 41,
    })
    continued_sql, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "account_type", "value": "WALLET"}],
        cursor=token,
        limit=2,
        db=make_db(),
    )
    assert '"line_key" = 7' in continued_sql
    assert '"tenant_key" > 41' in continued_sql



async def test_live_composite_pk_missing_component_is_not_stable():
    model_id = _uuid()
    src_col_id = _uuid()
    table_id = _uuid()
    measure = _measure(
        model_id=model_id, name="amount", source_column_id=src_col_id,
    )
    model = _model(slug="modely")
    grouping_dim = _dimension(model_id, "account_type", col_id=_uuid())
    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
            ("ModelColumn", src_col_id): types.SimpleNamespace(
                id=src_col_id, model_table_id=table_id,
            ),
            ("ModelTable", table_id): types.SimpleNamespace(
                id=table_id, physical_name="demo.payment",
            ),
        },
        execute_results=[
            [],
            [
                (_uuid(), "line_id", "line_key"),
                (_uuid(), "tenant_id", None),
            ],
            *_NO_MODEL_ROWS,  # the model read for the fallback columns
            [grouping_dim],
            [],
        ],
    )

    _sql, _model_id, spec, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "account_type", "value": "WALLET"}],
        cursor=None,
        limit=2,
        db=db,
    )
    assert spec.stable is False


async def test_leaf_order_by_without_pk_is_best_effort_not_total():
    """3546: when no PK-backed dimension exists, the ORDER BY is the full
    projection but NOT a strict total order. Two fact rows with identical
    projected values share the same sort position. This test documents the
    residual: the ORDER BY covers all projected columns but makes no
    guarantee of uniqueness without a PK dimension."""
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="amount")
    model = _model(slug="modely")
    dim = _dimension(model_id, "category", col_id=_uuid())

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
        },
        execute_results=[[], [dim], []],   # no DrillThroughSet, no PK
    )

    sql, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "category", "value": "Books"}],
        cursor=None,
        limit=None,
        db=db,
    )

    order_clause = sql[sql.index("ORDER BY"):sql.index("LIMIT")]
    # Without a PK tiebreaker, the ORDER BY should include all projected
    # columns (best-effort determinism) but no PK tail.
    assert '"category"' in order_clause
    assert '"amount"' in order_clause
    # The ORDER BY includes exactly the projection columns — no more, no less.
    # This is NOT a total order; it is the best the semantic path can achieve.
    # (If a PK dimension were modelled, it would appear as a trailing key.)


# --- F-019-05: operators implemented (not silently equality) ----------------


async def test_filter_operators_compiled_not_forced_to_equality():
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="amount")
    model = _model(slug="modely")
    dim = _dimension(model_id, "region", col_id=_uuid())

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
        },
        execute_results=[[], [dim], []],
    )

    sql, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "EMEA"}],
        filters=[
            {"column": "amount", "op": "gte", "value": 100},
            {"column": "status", "op": "in", "value": ["a", "b"]},
        ],
        cursor=None,
        limit=None,
        db=db,
    )

    assert '"amount" >= 100' in sql          # gte, NOT rewritten to =
    assert '"status" IN (\'a\', \'b\')' in sql  # in, NOT rewritten to =


async def test_unsupported_operator_raises_structured_error():
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="amount")
    model = _model(slug="modely")
    dim = _dimension(model_id, "region", col_id=_uuid())

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
        },
        execute_results=[[], [dim], []],
    )

    with pytest.raises(DrillSemanticError) as exc:
        await build_drill_sql(
            measure_id=measure.id,
            hierarchy_id=None,
            grouping_levels=[{"column": "region", "value": "EMEA"}],
            filters=[{"column": "x", "op": "regex", "value": ".*"}],
            cursor=None,
            limit=None,
            db=db,
        )
    assert exc.value.error_code == "DrillThroughUnsupportedOperator"


# ---------------------------------------------------------------------------
# Bug-5344 — pivot/drill ordering & the GROUP-BY-measure antipattern guard.
#
# Matrix covering: leaf measure-only (no dim / no curation), leaf with a
# grouping dimension, leaf with curated detail columns, and the hierarchy
# step-down — asserting in every case that (1) a MEASURE is NEVER in GROUP BY
# (the antipattern), and (2) the leaf detail surfaces the BIGGEST contributing
# rows first (measure DESC), never a wall of the smallest values (the "drill
# to 0s" defect).
# ---------------------------------------------------------------------------


def _order_clause(sql: str) -> str:
    return sql[sql.index("ORDER BY"):sql.index("LIMIT")]


async def test_bug5344_leaf_measure_only_orders_measure_desc():
    """Measure-only drill (no dimension, no curated detail columns): leaf detail
    ordered by the measure DESCENDING (biggest contributors first), no GROUP BY,
    no aggregation. Reproduces the exact 'drill to 0s' scenario."""
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="tax_amount", default_agg="SUM")
    model = _model(slug="modell")
    db = _make_db(
        get_map={("Measure", measure.id): measure, ("Model", model_id): model},
        execute_results=[[], [], [], []],  # _load_curation (no drill set); rest unused
    )
    sql, _mid, _off, _lim, _dim, drill_mode, *_ = await build_drill_sql(
        measure_id=measure.id, hierarchy_id=None, grouping_levels=[],
        cursor=None, limit=50, db=db,
    )
    assert drill_mode == "leaf"
    assert "GROUP BY" not in sql                 # antipattern guard
    assert "SUM(" not in sql                      # un-aggregated detail rows
    oc = _order_clause(sql)
    assert '"tax_amount" DESC' in oc              # Bug-5344: biggest first, not 0s
    assert oc.count("DESC") == 1
    assert sql.startswith('SELECT "tax_amount" FROM "modell"')


async def test_bug5344_leaf_with_dimension_measure_desc_dim_asc():
    """Leaf with a grouping dimension: dimension stays ASC (stable key), the
    un-aggregated measure value sorts DESC, no measure in GROUP BY."""
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="amount", default_agg="SUM")
    model = _model(slug="modely")
    day_dim = _dimension(model_id, "business_date", col_id=_uuid())
    db = _make_db(
        get_map={("Measure", measure.id): measure, ("Model", model_id): model},
        execute_results=[
            [],          # _load_curation
            [day_dim],   # _load_dimensions_by_name
            [],          # HierarchyLevel → leaf
        ],
    )
    sql, _mid, _off, _lim, _dim, drill_mode, *_ = await build_drill_sql(
        measure_id=measure.id, hierarchy_id=None,
        grouping_levels=[{"column": "business_date", "value": "2025-03-15"}],
        cursor=None, limit=50, db=db,
    )
    assert drill_mode == "leaf"
    assert "GROUP BY" not in sql
    oc = _order_clause(sql)
    assert '"business_date"' in oc and '"business_date" DESC' not in oc  # dim ASC
    assert '"amount" DESC' in oc                                         # measure DESC


@pytest.mark.parametrize(
    "default_agg,period_rule",
    [("sum", "last_non_empty"), ("p50", None)],
)
async def test_drill_step_down_defers_measure_aggregation_to_the_model(default_agg, period_rule):
    model_id = _uuid()
    hier_id = _uuid()
    year_uda, month_uda = _uuid(), _uuid()
    measure = _measure(model_id=model_id, name="amount", default_agg=default_agg)
    measure.semi_additive_behavior = period_rule
    model = _model(slug="modely")
    year_dim = _dimension(model_id, "year", uda_id=year_uda)
    month_dim = _dimension(model_id, "month", display_name="Month", uda_id=month_uda)
    year_lvl = _level(hier_id, 0, "Year", year_uda)
    month_lvl = _level(hier_id, 1, "Month", month_uda)
    hier = _hierarchy(hier_id, model_id, "date_hierarchy")
    db = _make_db(
        get_map={("Measure", measure.id): measure, ("Model", model_id): model},
        execute_results=[
            [], [year_dim], [year_lvl], [hier], [year_lvl, month_lvl], [month_dim],
        ],
    )
    sql, _mid, _off, _lim, _dim, drill_mode, *_ = await build_drill_sql(
        measure_id=measure.id, hierarchy_id=hier_id,
        grouping_levels=[{"column": "year", "value": "2025"}],
        cursor=None, limit=50, db=db,
    )
    assert drill_mode == "hierarchy"
    query = parse_sql_to_ir(sql, str(model_id), protocol="jdbc")
    assert query.grain == ["month"]
    assert query.ungrouped_bare_columns == ["amount"]
    assert not query.requested_measures


# ===========================================================================
# 5262+3971 — Snapshot-aligned metadata resolution
# ===========================================================================


def _snapshot(*, model_id, measures=None, dimensions=None,
              hierarchies=None, drill_through_sets=None,
              columns=None, tables=None, joins=None):
    """Build a minimal snapshot_json dict for testing."""
    return {
        "schema_version": 1,
        "model": {"id": str(model_id), "slug": "modely"},
        "measures": measures or [],
        "dimensions": dimensions or [],
        "hierarchies": hierarchies or [],
        "drill_through_sets": drill_through_sets or [],
        "columns": columns or [],
        "tables": tables or [],
        "joins": joins or [],
    }


def _snap_join(join_id, left_table_id, right_table_id, join_type="many_to_one"):
    return {
        "id": str(join_id),
        "left_table_id": str(left_table_id),
        "right_table_id": str(right_table_id),
        "join_type": join_type,
    }


def _snap_measure(measure_id, model_id, name="amount", default_agg="SUM",
                  source_column_id=None, uda_id=None):
    d = {
        "id": str(measure_id), "model_id": str(model_id),
        "name": name, "default_agg": default_agg,
    }
    if source_column_id:
        d["source_column_id"] = str(source_column_id)
    if uda_id:
        d["user_defined_attribute_id"] = str(uda_id)
    return d


def _snap_dimension(dim_id, model_id, name, display_name=None,
                    source_column_id=None, uda_id=None):
    d = {
        "id": str(dim_id), "model_id": str(model_id),
        "name": name, "display_name": display_name or name,
    }
    if source_column_id:
        d["source_column_id"] = str(source_column_id)
    if uda_id:
        d["user_defined_attribute_id"] = str(uda_id)
    return d


def _snap_hierarchy(hier_id, model_id, name, levels):
    return {
        "id": str(hier_id), "model_id": str(model_id),
        "name": name, "levels": levels,
    }


def _snap_level(ordinal, name, key_attribute_id,
                key_attribute_source="user_defined_attribute",
                level_id=None):
    return {
        "id": str(level_id or _uuid()), "ordinal": ordinal,
        "name": name, "key_attribute_id": str(key_attribute_id),
        "key_attribute_source": key_attribute_source,
    }


def _snap_drill_set(measure_id, *, detail_columns=None,
                    joined_dimension_ids=None, row_limit_override=None,
                    source_table_id=None, source_join_path=None):
    d = {"id": str(_uuid()), "measure_id": str(measure_id)}
    if detail_columns is not None:
        d["detail_columns"] = detail_columns
    if joined_dimension_ids is not None:
        d["joined_dimension_ids"] = joined_dimension_ids
    if row_limit_override is not None:
        d["row_limit_override"] = row_limit_override
    if source_table_id is not None:
        d["source_table_id"] = str(source_table_id)
    if source_join_path is not None:
        d["source_join_path"] = source_join_path
    return d


def _snap_column(col_id, table_id, column_name, is_primary_key=False):
    return {
        "id": str(col_id), "model_table_id": str(table_id),
        "column_name": column_name, "is_primary_key": is_primary_key,
    }


def _snap_table(table_id, physical_name):
    return {"id": str(table_id), "physical_name": physical_name}


def _model_with_version(slug="modely", deployed_version_id=None):
    return types.SimpleNamespace(
        id=_uuid(), project_id=_uuid(), slug=slug,
        deployed_version_id=deployed_version_id,
    )


def _model_version(version_id, model_id, snapshot_json):
    return types.SimpleNamespace(
        id=version_id, model_id=model_id,
        snapshot_json=snapshot_json,
        version_number=1,
    )


def _make_snapshot_db(*, get_map=None, execute_results=None):
    """Build a fake AsyncSession with snapshot-aware get()."""
    db = AsyncMock()
    _get_map = get_map or {}

    async def fake_get(cls, pk):
        cls_name = cls.__name__ if hasattr(cls, '__name__') else str(cls)
        return _get_map.get((cls_name, pk))

    db.get = AsyncMock(side_effect=fake_get)
    if execute_results:
        db.execute = AsyncMock(side_effect=[FakeResult(r) for r in execute_results])
    else:
        db.execute = AsyncMock(return_value=FakeResult([]))
    return db


async def test_snapshot_leaf_drill_uses_deployed_dimensions():
    """5262+3971: build_drill_sql resolves dimensions from the deployed
    snapshot, not live tables. A dimension renamed in the live DB but
    not yet redeployed must still appear under its deployed name."""
    model_id = _uuid()
    version_id = _uuid()
    measure_id = _uuid()
    src_col_id = _uuid()
    dim_col_id = _uuid()

    # Snapshot has the dimension named "region" (deployed state)
    snap_json = _snapshot(
        model_id=model_id,
        measures=[_snap_measure(measure_id, model_id, "amount",
                                source_column_id=src_col_id)],
        dimensions=[_snap_dimension(_uuid(), model_id, "region",
                                    source_column_id=dim_col_id)],
    )
    model = _model_with_version(slug="modely", deployed_version_id=version_id)
    model.id = model_id
    version = _model_version(version_id, model_id, snap_json)

    # Live DB has the measure (needed for initial lookup) and model
    live_measure = _measure(model_id=model_id, name="amount")
    live_measure.id = measure_id

    db = _make_snapshot_db(
        get_map={
            ("Measure", measure_id): live_measure,
            ("Model", model_id): model,
            ("ModelVersion", version_id): version,
        },
    )

    sql, _, _, _, _, drill_mode, *_ = await build_drill_sql(
        measure_id=measure_id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "US"}],
        cursor=None,
        limit=50,
        db=db,
    )

    assert drill_mode == "leaf"
    assert '"region"' in sql
    assert 'FROM "modely"' in sql
    # The dimension was resolved from the snapshot, not from live DB queries
    # (db.execute was not called for dimension loading)


def _deployed_hierarchy():
    model_id = _uuid()
    version_id = _uuid()
    measure_id = _uuid()
    hier_id = _uuid()
    year_uda = _uuid()
    month_uda = _uuid()
    year_dim_id = _uuid()
    month_dim_id = _uuid()

    snap_json = _snapshot(
        model_id=model_id,
        measures=[_snap_measure(measure_id, model_id, "amount")],
        dimensions=[
            _snap_dimension(year_dim_id, model_id, "year", uda_id=year_uda),
            _snap_dimension(month_dim_id, model_id, "month",
                            display_name="Month", uda_id=month_uda),
        ],
        hierarchies=[_snap_hierarchy(hier_id, model_id, "date_hierarchy", [
            _snap_level(0, "Year", year_uda),
            _snap_level(1, "Month", month_uda),
        ])],
    )
    model = _model_with_version(slug="modely", deployed_version_id=version_id)
    model.id = model_id
    version = _model_version(version_id, model_id, snap_json)

    live_measure = _measure(model_id=model_id, name="amount")
    live_measure.id = measure_id

    db = _make_snapshot_db(
        get_map={
            ("Measure", measure_id): live_measure,
            ("Model", model_id): model,
            ("ModelVersion", version_id): version,
        },
    )
    return db, model, measure_id, hier_id


async def test_snapshot_hierarchy_drill_uses_deployed_hierarchy():
    """5262+3971: hierarchy drill-down resolves levels from the deployed
    snapshot."""
    db, _, measure_id, _ = _deployed_hierarchy()
    sql, _, _, _, drill_dim, drill_mode, _, drillable, *_ = await build_drill_sql(
        measure_id=measure_id,
        hierarchy_id=None,
        grouping_levels=[{"column": "year", "value": 2025}],
        cursor=None,
        limit=100,
        db=db,
    )

    assert drill_mode == "hierarchy"
    assert drill_dim is not None
    assert drill_dim.name == "month"
    assert 'GROUP BY "month"' in sql
    assert len(drillable) == 1


async def test_snapshot_measure_not_deployed_raises():
    """5262+3971: a measure that exists in live DB but not in the deployed
    snapshot must raise DRILL_MEASURE_NOT_DEPLOYED."""
    model_id = _uuid()
    version_id = _uuid()
    measure_id = _uuid()
    deployed_measure_id = _uuid()  # different measure in snapshot

    snap_json = _snapshot(
        model_id=model_id,
        measures=[_snap_measure(deployed_measure_id, model_id, "old_amount")],
        dimensions=[_snap_dimension(_uuid(), model_id, "region")],
    )
    model = _model_with_version(slug="modely", deployed_version_id=version_id)
    model.id = model_id
    version = _model_version(version_id, model_id, snap_json)

    live_measure = _measure(model_id=model_id, name="new_measure")
    live_measure.id = measure_id

    db = _make_snapshot_db(
        get_map={
            ("Measure", measure_id): live_measure,
            ("Model", model_id): model,
            ("ModelVersion", version_id): version,
        },
    )

    with pytest.raises(DrillSemanticError) as exc:
        await build_drill_sql(
            measure_id=measure_id,
            hierarchy_id=None,
            grouping_levels=[{"column": "region", "value": "US"}],
            cursor=None,
            limit=50,
            db=db,
        )

    assert exc.value.error_code == "DRILL_MEASURE_NOT_DEPLOYED"


async def test_snapshot_curation_detail_columns_resolved():
    """5262+3971: drill-through set detail columns are resolved from the
    deployed snapshot, including the 5261 validation."""
    model_id = _uuid()
    version_id = _uuid()
    measure_id = _uuid()
    src_col_id = _uuid()
    detail_col_id = _uuid()
    table_id = _uuid()
    dim_id = _uuid()

    snap_json = _snapshot(
        model_id=model_id,
        measures=[_snap_measure(measure_id, model_id, "amount",
                                source_column_id=src_col_id)],
        dimensions=[
            _snap_dimension(dim_id, model_id, "order_id",
                            source_column_id=detail_col_id),
            _snap_dimension(_uuid(), model_id, "region",
                            source_column_id=_uuid()),
        ],
        drill_through_sets=[
            _snap_drill_set(measure_id, detail_columns=[str(detail_col_id)]),
        ],
        columns=[
            _snap_column(src_col_id, table_id, "amount_col"),
            _snap_column(detail_col_id, table_id, "order_id_col"),
        ],
        tables=[_snap_table(table_id, "orders")],
    )
    model = _model_with_version(slug="modely", deployed_version_id=version_id)
    model.id = model_id
    version = _model_version(version_id, model_id, snap_json)

    live_measure = _measure(model_id=model_id, name="amount",
                            source_column_id=src_col_id)
    live_measure.id = measure_id

    db = _make_snapshot_db(
        get_map={
            ("Measure", measure_id): live_measure,
            ("Model", model_id): model,
            ("ModelVersion", version_id): version,
        },
    )

    sql, *rest = await build_drill_sql(
        measure_id=measure_id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "EMEA"}],
        cursor=None,
        limit=None,
        db=db,
    )
    fact_table = rest[-2]

    assert '"order_id"' in sql
    assert fact_table == "orders"


async def test_no_snapshot_falls_back_to_live():
    """When a model has no deployed_version_id, drill reads from live tables
    (the pre-5262+3971 behavior)."""
    model_id = _uuid()
    measure = _measure(model_id=model_id, name="amount")
    # Model without deployed_version_id
    model = types.SimpleNamespace(id=model_id, slug="modely",
                                  deployed_version_id=None)
    dim = _dimension(model_id, "region", col_id=_uuid())

    db = _make_db(
        get_map={
            ("Measure", measure.id): measure,
            ("Model", model_id): model,
        },
        execute_results=[
            [],         # _load_curation -> no DrillThroughSet
            [dim],      # _load_dimensions_by_name
            [],         # HierarchyLevel -> leaf
        ],
    )

    sql, *_ = await build_drill_sql(
        measure_id=measure.id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "US"}],
        cursor=None,
        limit=50,
        db=db,
    )

    assert '"region"' in sql
    assert 'FROM "modely"' in sql


async def test_snapshot_pk_tiebreaker_resolved():
    """5262+3971: PK tiebreaker dimension resolved from snapshot."""
    model_id = _uuid()
    version_id = _uuid()
    measure_id = _uuid()
    src_col_id = _uuid()
    pk_col_id = _uuid()
    table_id = _uuid()

    snap_json = _snapshot(
        model_id=model_id,
        measures=[_snap_measure(measure_id, model_id, "amount",
                                source_column_id=src_col_id)],
        dimensions=[
            _snap_dimension(_uuid(), model_id, "region",
                            source_column_id=_uuid()),
            _snap_dimension(_uuid(), model_id, "txn_id",
                            source_column_id=pk_col_id),
        ],
        columns=[
            _snap_column(src_col_id, table_id, "amount_col"),
            _snap_column(pk_col_id, table_id, "txn_id_col",
                         is_primary_key=True),
        ],
        tables=[_snap_table(table_id, "payments")],
    )
    model = _model_with_version(slug="modely", deployed_version_id=version_id)
    model.id = model_id
    version = _model_version(version_id, model_id, snap_json)

    live_measure = _measure(model_id=model_id, name="amount",
                            source_column_id=src_col_id)
    live_measure.id = measure_id

    db = _make_snapshot_db(
        get_map={
            ("Measure", measure_id): live_measure,
            ("Model", model_id): model,
            ("ModelVersion", version_id): version,
        },
    )

    sql, *_ = await build_drill_sql(
        measure_id=measure_id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "US"}],
        cursor=None,
        limit=50,
        db=db,
    )

    # PK tiebreaker from snapshot should be in ORDER BY
    assert '"txn_id"' in sql
    order_clause = sql[sql.index("ORDER BY"):sql.index("LIMIT")]
    assert '"txn_id"' in order_clause


async def test_snapshot_composite_pk_continuation_uses_every_component():
    """R1 HIGH snapshot parity: a repeated first PK component advances on the
    second component rather than skipping or repeating the row."""
    model_id = _uuid()
    version_id = _uuid()
    measure_id = _uuid()
    src_col_id = _uuid()
    pk_a_id = _uuid()
    pk_b_id = _uuid()
    table_id = _uuid()
    grouping_col_id = _uuid()

    snap_json = _snapshot(
        model_id=model_id,
        measures=[_snap_measure(
            measure_id, model_id, "amount", source_column_id=src_col_id,
        )],
        dimensions=[
            _snap_dimension(
                _uuid(), model_id, "region", source_column_id=grouping_col_id,
            ),
            _snap_dimension(
                _uuid(), model_id, "line_key", source_column_id=pk_a_id,
            ),
            _snap_dimension(
                _uuid(), model_id, "tenant_key", source_column_id=pk_b_id,
            ),
        ],
        columns=[
            _snap_column(src_col_id, table_id, "amount_col"),
            _snap_column(grouping_col_id, table_id, "region_col"),
            _snap_column(pk_b_id, table_id, "tenant_id", is_primary_key=True),
            _snap_column(pk_a_id, table_id, "line_id", is_primary_key=True),
        ],
        tables=[_snap_table(table_id, "payments")],
    )
    model = _model_with_version(slug="modely", deployed_version_id=version_id)
    model.id = model_id
    version = _model_version(version_id, model_id, snap_json)
    live_measure = _measure(
        model_id=model_id, name="amount", source_column_id=src_col_id,
    )
    live_measure.id = measure_id

    def make_db():
        return _make_snapshot_db(
            get_map={
                ("Measure", measure_id): live_measure,
                ("Model", model_id): model,
                ("ModelVersion", version_id): version,
            },
        )

    sql, _, spec, *_ = await build_drill_sql(
        measure_id=measure_id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "US"}],
        cursor=None,
        limit=2,
        db=make_db(),
    )
    assert spec.stable is True
    order_clause = sql[sql.index("ORDER BY"):sql.index("LIMIT")]
    assert order_clause.index('"line_key"') < order_clause.index('"tenant_key"')

    token = spec.encode({
        "region": "US",
        "amount": 10,
        "line_key": 7,
        "tenant_key": 41,
    })
    continued_sql, *_ = await build_drill_sql(
        measure_id=measure_id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "US"}],
        cursor=token,
        limit=2,
        db=make_db(),
    )
    assert '"line_key" = 7' in continued_sql
    assert '"tenant_key" > 41' in continued_sql

    # Bug-11208: every page re-enters the ordinary persona-bound leaf path.
    import sqlite3
    import sqlglot
    from unittest.mock import patch
    from src.parsing.sql_parser import parse_sql_to_ir
    from src.security.persona_gate import bind_query_with_persona_surface
    from src.semantic.snapshot_resolver import DeployedShape
    from test_binder_visibility_cascade import _ScopedBindDB

    dimensions = [types.SimpleNamespace(
        id=name, name=name, source_column_id="col-" + name,
    ) for name in ("region", "line_key", "tenant_key")]
    amount = types.SimpleNamespace(
        id="measure-amount", name="amount", default_agg="sum",
        is_additive=True, source_column_id="col-amount",
    )
    shape = DeployedShape(
        measures=[amount], dimensions=dimensions, hidden_column_ids=set(),
        physical_columns_all={"region_col", "line_id", "tenant_id", "amount_col"},
        physical_columns_visible={"region_col", "line_id", "tenant_id", "amount_col"},
        hierarchy_rows=[], columns_by_id={
            "col-" + name: {"column_name": physical, "data_type": dtype}
            for name, physical, dtype in (
                ("region", "region_col", "TEXT"), ("line_key", "line_id", "INTEGER"),
                ("tenant_key", "tenant_id", "INTEGER"), ("amount", "amount_col", "NUMERIC"),
            )
        },
    )
    persona = types.SimpleNamespace(
        id=_uuid(), model_id=str(model.id), name="Leaf viewer",
        included_measure_ids=["measure-amount"],
        included_dimension_ids=["region", "line_key", "tenant_key"],
        included_hierarchy_ids=[], default_filters={},
    )
    binding_model = types.SimpleNamespace(
        id=model.id, slug=model.slug, deployed_version_id="fixture-v1",
    )
    with (
        patch("src.semantic.binder._load_model", new=AsyncMock(return_value=binding_model)),
        patch("src.semantic.binder.resolve_deployed_shape", new=AsyncMock(return_value=shape)),
    ):
        query = parse_sql_to_ir(continued_sql, str(model.id))
        query.drill_detail_rows = True
        bound = await bind_query_with_persona_surface(query, _ScopedBindDB(), persona=persona)
        assert not bound.logical_query.has_complex_sql
        persona.included_dimension_ids = ["region", "line_key"]
        from fastapi import HTTPException
        denied_query = parse_sql_to_ir(continued_sql, str(model.id))
        denied_query.drill_detail_rows = True
        with pytest.raises(HTTPException) as denied:
            await bind_query_with_persona_surface(
                denied_query, _ScopedBindDB(), persona=persona,
            )
        assert denied.value.status_code == 403
        assert denied.value.detail["error_code"] == "OBJECT_NOT_AVAILABLE"

    # Equal projected values remain separate through their full composite PK.
    with sqlite3.connect(":memory:") as source:
        source.execute("CREATE TABLE modely(region TEXT, amount REAL, line_key INT, tenant_key INT)")
        source.executemany("INSERT INTO modely VALUES (?, ?, ?, ?)", [
            ("US", 10, 7, 40), ("US", 10, 7, 41),
            ("US", 10, 7, 42), ("US", 9, 7, 43), ("EU", 999, 1, 1),
        ])
        # The detail columns are the attributes of the measure's own table,
        # by name (line_key, region, tenant_key), then the measure.
        assert source.execute(continued_sql).fetchall() == [
            (7, "US", 42, 10), (7, "US", 43, 9),
        ]


async def test_snapshot_composite_pk_missing_dimension_refuses_stability():
    model_id = _uuid()
    version_id = _uuid()
    measure_id = _uuid()
    src_col_id = _uuid()
    pk_a_id = _uuid()
    pk_b_id = _uuid()
    table_id = _uuid()
    region_col_id = _uuid()
    snap_json = _snapshot(
        model_id=model_id,
        measures=[_snap_measure(
            measure_id, model_id, "amount", source_column_id=src_col_id,
        )],
        dimensions=[
            _snap_dimension(
                _uuid(), model_id, "region", source_column_id=region_col_id,
            ),
            _snap_dimension(
                _uuid(), model_id, "line_key", source_column_id=pk_a_id,
            ),
        ],
        columns=[
            _snap_column(src_col_id, table_id, "amount_col"),
            _snap_column(region_col_id, table_id, "region_col"),
            _snap_column(pk_a_id, table_id, "line_id", is_primary_key=True),
            _snap_column(pk_b_id, table_id, "tenant_id", is_primary_key=True),
        ],
        tables=[_snap_table(table_id, "payments")],
    )
    model = _model_with_version(slug="modely", deployed_version_id=version_id)
    model.id = model_id
    version = _model_version(version_id, model_id, snap_json)
    live_measure = _measure(
        model_id=model_id, name="amount", source_column_id=src_col_id,
    )
    live_measure.id = measure_id
    db = _make_snapshot_db(get_map={
        ("Measure", measure_id): live_measure,
        ("Model", model_id): model,
        ("ModelVersion", version_id): version,
    })

    _sql, _model_id, spec, *_ = await build_drill_sql(
        measure_id=measure_id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "US"}],
        cursor=None,
        limit=2,
        db=db,
    )
    assert spec.stable is False


# ===========================================================================
# F-019-01 — expanding-override multiplication guard (snapshot path)
# ===========================================================================


def test_path_cardinality_reads_the_declared_cardinality_field():
    """Join-orientation contract (invariant 3): the classification reads
    ``Join.cardinality``, not the orientation field the two used to share.

    A snapshot join carrying a real orientation token (everything the write
    API has accepted since Bug-7775) used to classify as "mixed" whatever its
    true fan-out was, so the expanding-override guard refused valid overrides.
    A snapshot written before the split has no ``cardinality`` key at all, and
    must keep falling back to the legacy token in ``join_type``.
    """
    from shared.semantic.drill_curation import drill_path_cardinality

    fact = _uuid()
    dim = _uuid()

    declared = types.SimpleNamespace(
        left_table_id=fact, right_table_id=dim,
        join_type="left", cardinality="many_to_one",
    )
    assert drill_path_cardinality(fact, [declared]) == "many-to-one"

    undeclared = types.SimpleNamespace(
        left_table_id=fact, right_table_id=dim,
        join_type="left", cardinality=None,
    )
    assert drill_path_cardinality(fact, [undeclared]) == "mixed", (
        "an undeclared fan-out is UNKNOWN, and an expanding hop repeats the "
        "parent measure across child rows — the guard must stay closed"
    )

    legacy = types.SimpleNamespace(
        left_table_id=fact, right_table_id=dim, join_type="many_to_one",
    )
    assert drill_path_cardinality(fact, [legacy]) == "many-to-one"


def testdrill_path_cardinality_classifies_expansion():
    """Unit: drill_path_cardinality mirrors model-service cardinality — a
    one-to-many hop FROM the fact table is 'one-to-many' (expanding)."""
    from shared.semantic.drill_curation import drill_path_cardinality

    fact = _uuid()
    lines = _uuid()
    # Forward traversal fact->lines, one_to_many edge.
    j_fwd = types.SimpleNamespace(
        left_table_id=fact, right_table_id=lines, join_type="one_to_many",
    )
    assert drill_path_cardinality(fact, [j_fwd]) == "one-to-many"

    # many_to_one lookup fact->dim: non-expanding.
    dim = _uuid()
    j_lookup = types.SimpleNamespace(
        left_table_id=fact, right_table_id=dim, join_type="many_to_one",
    )
    assert drill_path_cardinality(fact, [j_lookup]) == "many-to-one"

    # Reverse traversal inverts: a many_to_one edge stored lines->fact, but
    # traversed FROM fact, becomes one-to-many (expanding).
    j_rev = types.SimpleNamespace(
        left_table_id=lines, right_table_id=fact, join_type="many_to_one",
    )
    assert drill_path_cardinality(fact, [j_rev]) == "one-to-many"

    # Empty path: nothing to expand.
    assert drill_path_cardinality(fact, []) == "none"

    # Fable-R1-F1: multi-hop path in fact→override order (the reversed
    # persisted path). Two hops: fact → mid (many_to_one) → lines
    # (one_to_many). Mixed cardinality.
    mid = _uuid()
    j1 = types.SimpleNamespace(
        left_table_id=fact, right_table_id=mid, join_type="many_to_one",
    )
    j2 = types.SimpleNamespace(
        left_table_id=mid, right_table_id=lines, join_type="one_to_many",
    )
    assert drill_path_cardinality(fact, [j1, j2]) == "mixed"

    # Two-hop all many_to_one (collapsing): safe.
    dim2 = _uuid()
    j3 = types.SimpleNamespace(
        left_table_id=fact, right_table_id=mid, join_type="many_to_one",
    )
    j4 = types.SimpleNamespace(
        left_table_id=mid, right_table_id=dim2, join_type="many_to_one",
    )
    assert drill_path_cardinality(fact, [j3, j4]) == "many-to-one"

    # Two-hop all one_to_many (expanding): unsafe.
    j5 = types.SimpleNamespace(
        left_table_id=fact, right_table_id=mid, join_type="one_to_many",
    )
    j6 = types.SimpleNamespace(
        left_table_id=mid, right_table_id=lines, join_type="one_to_many",
    )
    assert drill_path_cardinality(fact, [j5, j6]) == "one-to-many"


async def test_snapshot_expanding_source_override_is_rejected():
    """F-019-01: on the DEPLOYED (snapshot) path, an expanding one-to-many
    source override that would multiply the parent fact measure is rejected."""
    model_id = _uuid()
    version_id = _uuid()
    measure_id = _uuid()
    src_col_id = _uuid()
    dim_col_id = _uuid()
    fact_table_id = _uuid()
    override_table_id = _uuid()
    join_id = _uuid()

    snap_json = _snapshot(
        model_id=model_id,
        measures=[_snap_measure(measure_id, model_id, "amount",
                                source_column_id=src_col_id)],
        dimensions=[_snap_dimension(_uuid(), model_id, "region",
                                    source_column_id=dim_col_id)],
        columns=[
            # Measure's value column lives on the FACT (coarser) table.
            _snap_column(src_col_id, fact_table_id, "amount"),
            _snap_column(dim_col_id, override_table_id, "region"),
        ],
        tables=[
            _snap_table(fact_table_id, "orders"),
            _snap_table(override_table_id, "order_lines"),
        ],
        drill_through_sets=[_snap_drill_set(
            measure_id,
            source_table_id=override_table_id,
            source_join_path=[str(join_id)],
        )],
        joins=[_snap_join(join_id, fact_table_id, override_table_id, "one_to_many")],
    )
    model = _model_with_version(slug="modely", deployed_version_id=version_id)
    model.id = model_id
    version = _model_version(version_id, model_id, snap_json)

    live_measure = _measure(model_id=model_id, name="amount")
    live_measure.id = measure_id

    db = _make_snapshot_db(
        get_map={
            ("Measure", measure_id): live_measure,
            ("Model", model_id): model,
            ("ModelVersion", version_id): version,
        },
    )

    with pytest.raises(DrillSemanticError) as exc:
        await build_drill_sql(
            measure_id=measure_id,
            hierarchy_id=None,
            grouping_levels=[{"column": "region", "value": "US"}],
            cursor=None,
            limit=50,
            db=db,
        )
    assert exc.value.error_code == "DRILL_EXPANDING_OVERRIDE_MULTIPLIES_MEASURE"


async def test_snapshot_nonexpanding_source_override_is_allowed():
    """F-019-01: a many-to-one (non-expanding) source override on the snapshot
    path does not multiply the measure and is honoured."""
    model_id = _uuid()
    version_id = _uuid()
    measure_id = _uuid()
    src_col_id = _uuid()
    dim_col_id = _uuid()
    fact_table_id = _uuid()
    override_table_id = _uuid()
    join_id = _uuid()

    snap_json = _snapshot(
        model_id=model_id,
        measures=[_snap_measure(measure_id, model_id, "amount",
                                source_column_id=src_col_id)],
        dimensions=[_snap_dimension(_uuid(), model_id, "region",
                                    source_column_id=dim_col_id)],
        columns=[
            _snap_column(src_col_id, fact_table_id, "amount"),
            _snap_column(dim_col_id, override_table_id, "region"),
        ],
        tables=[
            _snap_table(fact_table_id, "orders"),
            _snap_table(override_table_id, "customers"),
        ],
        drill_through_sets=[_snap_drill_set(
            measure_id,
            source_table_id=override_table_id,
            source_join_path=[str(join_id)],
        )],
        joins=[_snap_join(join_id, fact_table_id, override_table_id, "many_to_one")],
    )
    model = _model_with_version(slug="modely", deployed_version_id=version_id)
    model.id = model_id
    version = _model_version(version_id, model_id, snap_json)

    live_measure = _measure(model_id=model_id, name="amount")
    live_measure.id = measure_id

    db = _make_snapshot_db(
        get_map={
            ("Measure", measure_id): live_measure,
            ("Model", model_id): model,
            ("ModelVersion", version_id): version,
        },
    )

    sql, *_ = await build_drill_sql(
        measure_id=measure_id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "US"}],
        cursor=None,
        limit=50,
        db=db,
    )
    # Build succeeds; leaf projection present.
    assert 'FROM "modely"' in sql


async def test_snapshot_unresolvable_join_path_is_rejected():
    """Opus-R1-F2 (snapshot path): a saved source_join_path with stale join
    IDs that don't exist in the snapshot is rejected (unknowable cardinality)."""
    model_id = _uuid()
    version_id = _uuid()
    measure_id = _uuid()
    src_col_id = _uuid()
    dim_col_id = _uuid()
    fact_table_id = _uuid()
    override_table_id = _uuid()
    stale_join_id = _uuid()  # no join with this ID in the snapshot

    snap_json = _snapshot(
        model_id=model_id,
        measures=[_snap_measure(measure_id, model_id, "amount",
                                source_column_id=src_col_id)],
        dimensions=[_snap_dimension(_uuid(), model_id, "region",
                                    source_column_id=dim_col_id)],
        columns=[
            _snap_column(src_col_id, fact_table_id, "amount"),
            _snap_column(dim_col_id, override_table_id, "region"),
        ],
        tables=[
            _snap_table(fact_table_id, "orders"),
            _snap_table(override_table_id, "order_lines"),
        ],
        drill_through_sets=[_snap_drill_set(
            measure_id,
            source_table_id=override_table_id,
            source_join_path=[str(stale_join_id)],
        )],
        joins=[],  # no join rows — the saved ID is stale
    )
    model = _model_with_version(slug="modely", deployed_version_id=version_id)
    model.id = model_id
    version = _model_version(version_id, model_id, snap_json)

    live_measure = _measure(model_id=model_id, name="amount")
    live_measure.id = measure_id

    db = _make_snapshot_db(
        get_map={
            ("Measure", measure_id): live_measure,
            ("Model", model_id): model,
            ("ModelVersion", version_id): version,
        },
    )

    with pytest.raises(DrillSemanticError) as exc:
        await build_drill_sql(
            measure_id=measure_id,
            hierarchy_id=None,
            grouping_levels=[{"column": "region", "value": "US"}],
            cursor=None,
            limit=50,
            db=db,
        )
    assert exc.value.error_code == "DRILL_JOIN_PATH_UNRESOLVABLE"


async def test_snapshot_multihop_expanding_override_in_persisted_order_is_rejected():
    """Fable-R1-F1: a 2-hop expanding path in persisted (override->fact) order
    must be correctly classified after reversal. The persisted order is
    lines->mid->fact, which reversed is fact->mid->lines. If fact->mid is
    many_to_one and mid->lines is one_to_many, the path expands and must be
    rejected."""
    model_id = _uuid()
    version_id = _uuid()
    measure_id = _uuid()
    src_col_id = _uuid()
    dim_col_id = _uuid()
    fact_table_id = _uuid()
    mid_table_id = _uuid()
    override_table_id = _uuid()
    join1_id = _uuid()
    join2_id = _uuid()

    # Persisted order: override->mid->fact. Join1: lines->mid (many_to_one).
    # Join2: mid->fact (many_to_one). Reversed from fact: fact->mid
    # (one_to_many) -> lines (one_to_many) -> expanding.
    snap_json = _snapshot(
        model_id=model_id,
        measures=[_snap_measure(measure_id, model_id, "amount",
                                source_column_id=src_col_id)],
        dimensions=[_snap_dimension(_uuid(), model_id, "region",
                                    source_column_id=dim_col_id)],
        columns=[
            _snap_column(src_col_id, fact_table_id, "amount"),
            _snap_column(dim_col_id, override_table_id, "region"),
        ],
        tables=[
            _snap_table(fact_table_id, "orders"),
            _snap_table(mid_table_id, "intermediate"),
            _snap_table(override_table_id, "order_lines"),
        ],
        drill_through_sets=[_snap_drill_set(
            measure_id,
            source_table_id=override_table_id,
            # Persisted order: override(lines) -> mid -> fact
            source_join_path=[str(join1_id), str(join2_id)],
        )],
        joins=[
            # lines -> mid: many_to_one (from override perspective)
            _snap_join(join1_id, override_table_id, mid_table_id, "many_to_one"),
            # mid -> fact: many_to_one (from override perspective)
            _snap_join(join2_id, mid_table_id, fact_table_id, "many_to_one"),
        ],
    )
    model = _model_with_version(slug="modely", deployed_version_id=version_id)
    model.id = model_id
    version = _model_version(version_id, model_id, snap_json)

    live_measure = _measure(model_id=model_id, name="amount")
    live_measure.id = measure_id

    db = _make_snapshot_db(
        get_map={
            ("Measure", measure_id): live_measure,
            ("Model", model_id): model,
            ("ModelVersion", version_id): version,
        },
    )

    with pytest.raises(DrillSemanticError) as exc:
        await build_drill_sql(
            measure_id=measure_id,
            hierarchy_id=None,
            grouping_levels=[{"column": "region", "value": "US"}],
            cursor=None,
            limit=50,
            db=db,
        )
    assert exc.value.error_code == "DRILL_EXPANDING_OVERRIDE_MULTIPLIES_MEASURE"


async def test_snapshot_multihop_nonexpanding_override_is_allowed():
    """Fable-R1-F1: a 2-hop non-expanding path in persisted order must be
    correctly classified after reversal and allowed."""
    model_id = _uuid()
    version_id = _uuid()
    measure_id = _uuid()
    src_col_id = _uuid()
    dim_col_id = _uuid()
    fact_table_id = _uuid()
    mid_table_id = _uuid()
    override_table_id = _uuid()
    join1_id = _uuid()
    join2_id = _uuid()

    # Persisted order: override->mid->fact. Join1: customers->mid
    # (one_to_many). Join2: mid->fact (one_to_many). Reversed from fact:
    # fact->mid (many_to_one) -> customers (many_to_one) -> collapsing (safe).
    snap_json = _snapshot(
        model_id=model_id,
        measures=[_snap_measure(measure_id, model_id, "amount",
                                source_column_id=src_col_id)],
        dimensions=[_snap_dimension(_uuid(), model_id, "region",
                                    source_column_id=dim_col_id)],
        columns=[
            _snap_column(src_col_id, fact_table_id, "amount"),
            _snap_column(dim_col_id, override_table_id, "region"),
        ],
        tables=[
            _snap_table(fact_table_id, "orders"),
            _snap_table(mid_table_id, "intermediate"),
            _snap_table(override_table_id, "customers"),
        ],
        drill_through_sets=[_snap_drill_set(
            measure_id,
            source_table_id=override_table_id,
            source_join_path=[str(join1_id), str(join2_id)],
        )],
        joins=[
            _snap_join(join1_id, override_table_id, mid_table_id, "one_to_many"),
            _snap_join(join2_id, mid_table_id, fact_table_id, "one_to_many"),
        ],
    )
    model = _model_with_version(slug="modely", deployed_version_id=version_id)
    model.id = model_id
    version = _model_version(version_id, model_id, snap_json)

    live_measure = _measure(model_id=model_id, name="amount")
    live_measure.id = measure_id

    db = _make_snapshot_db(
        get_map={
            ("Measure", measure_id): live_measure,
            ("Model", model_id): model,
            ("ModelVersion", version_id): version,
        },
    )

    sql, *_ = await build_drill_sql(
        measure_id=measure_id,
        hierarchy_id=None,
        grouping_levels=[{"column": "region", "value": "US"}],
        cursor=None,
        limit=50,
        db=db,
    )
    assert 'FROM "modely"' in sql


async def test_snapshot_override_without_attribute_metadata_fails_closed():
    """Missing attribute metadata leaves the override's cardinality unprovable."""
    model_id = _uuid()
    version_id = _uuid()
    measure_id = _uuid()
    uda_id = _uuid()
    dim_col_id = _uuid()
    fact_table_id = _uuid()
    override_table_id = _uuid()
    join_id = _uuid()

    snap_json = _snapshot(
        model_id=model_id,
        measures=[_snap_measure(measure_id, model_id, "amount", uda_id=uda_id)],
        dimensions=[_snap_dimension(_uuid(), model_id, "region",
                                    source_column_id=dim_col_id)],
        columns=[
            _snap_column(dim_col_id, override_table_id, "region"),
        ],
        tables=[
            _snap_table(fact_table_id, "orders"),
            _snap_table(override_table_id, "order_lines"),
        ],
        drill_through_sets=[_snap_drill_set(
            measure_id,
            source_table_id=override_table_id,
            source_join_path=[str(join_id)],
        )],
        joins=[_snap_join(join_id, fact_table_id, override_table_id, "one_to_many")],
    )
    model = _model_with_version(slug="modely", deployed_version_id=version_id)
    model.id = model_id
    version = _model_version(version_id, model_id, snap_json)

    live_measure = _uda_measure(model_id=model_id, name="amount", uda_id=uda_id)
    live_measure.id = measure_id

    db = _make_snapshot_db(
        get_map={
            ("Measure", measure_id): live_measure,
            ("Model", model_id): model,
            ("ModelVersion", version_id): version,
        },
    )

    with pytest.raises(DrillSemanticError) as exc:
        await build_drill_sql(
            measure_id=measure_id,
            hierarchy_id=None,
            grouping_levels=[{"column": "region", "value": "US"}],
            cursor=None,
            limit=50,
            db=db,
        )
    assert exc.value.error_code == "DRILL_INTRINSIC_TABLE_UNRESOLVABLE"


@pytest.mark.asyncio
async def test_drill_correlated_alternatives_keep_values_population_and_cursor_scope():
    import sqlite3
    model_id = _uuid()
    measure = _measure(model_id=model_id)
    model = _model(slug="modely")
    dimensions = [_dimension(model_id, name) for name in ("country", "product")]

    async def build(alternatives):
        db = _make_db(get_map={("Measure", measure.id): measure, ("Model", model_id): model},
                      execute_results=[[], dimensions, []])
        return await build_drill_sql(measure_id=measure.id, hierarchy_id=None,
            grouping_levels=[], grouping_alternatives=alternatives,
            filters=[{"column": "region", "value": "EU"}], limit=10, db=db,
            tenant_id="tenant-1", security_context={"user_identity": "viewer"})

    alternatives = [
        [{"column": "country", "value": "UK"}, {"column": "product", "value": "A"}],
        [{"column": "country", "value": "France"}, {"column": "product", "value": "B"}],
    ]
    sql, _, cursor_spec, _, _, mode, *_ = await build(alternatives)
    assert mode == "leaf"
    with sqlite3.connect(":memory:") as db:
        db.execute('CREATE TABLE modely (country TEXT, product TEXT, region TEXT, amount NUMERIC)')
        db.executemany('INSERT INTO modely VALUES (?, ?, ?, ?)', [
            ("UK", "A", "EU", 10), ("UK", "B", "EU", 99),
            ("France", "A", "EU", 88), ("France", "B", "EU", 20),
            ("UK", "A", "APAC", 1000),
        ])
        cursor = db.execute(sql)
        rows = [dict(zip([column[0] for column in cursor.description], row)) for row in cursor.fetchall()]
    assert {(row["country"], row["product"], row["amount"]) for row in rows} == {("UK", "A", 10), ("France", "B", 20)}
    swapped = [[{**coordinate, "value": "B" if coordinate["value"] == "A" else "A"}
                if coordinate["column"] == "product" else coordinate for coordinate in alternative]
               for alternative in alternatives]
    _, _, changed_scope, *_ = await build(swapped)
    assert cursor_spec.scope_digest != changed_scope.scope_digest

    with pytest.raises(DrillSemanticError, match="must be scalar values") as exc:
        await build([[], [{"column": "country", "value": ["UK", "France"]}]])
    assert exc.value.error_code == "DrillThroughBadOperand"



# ---------------------------------------------------------------------------
# Bug-11005: which columns the detail rows carry
# ---------------------------------------------------------------------------


def _detail_columns_fixture(*, drill_sets=None, default_ids=None, hidden=(),
                            line_cardinality="many_to_one", ambiguous_city=False,
                            region_alias=None):
    """A deployed model: fact table ``payments`` with attributes and one
    measure; ``cities``, which each payment looks up (many payments to one
    city); ``lines``, of which each payment has many; ``stores``, joined with
    no declared cardinality; and ``orphans``, joined to nothing. Returns
    (db factory, measure id)."""
    model_id, version_id, measure_id = _uuid(), _uuid(), _uuid()
    fact, other, lines, stores, orphans = (_uuid() for _ in range(5))
    columns = {name: _uuid() for name in (
        "amount", "region", "channel", "internal", "city", "line_note",
        "store", "orphan",
    )}
    attribute_id = _uuid()
    dims = {name: _uuid() for name in (
        "region", "channel", "internal", "city", "order_year", "broken",
        "line_note", "store", "orphan",
    )}
    snap = _snapshot(
        model_id=model_id,
        measures=[_snap_measure(measure_id, model_id, "amount", source_column_id=columns["amount"])],
        dimensions=[
            _snap_dimension(dims["region"], model_id, "region", source_column_id=columns["region"]),
            _snap_dimension(dims["channel"], model_id, "channel", source_column_id=columns["channel"]),
            _snap_dimension(dims["internal"], model_id, "internal", source_column_id=columns["internal"]),
            _snap_dimension(dims["city"], model_id, "city", source_column_id=columns["city"]),
            _snap_dimension(dims["line_note"], model_id, "line_note", source_column_id=columns["line_note"]),
            _snap_dimension(dims["store"], model_id, "store", source_column_id=columns["store"]),
            _snap_dimension(dims["orphan"], model_id, "orphan", source_column_id=columns["orphan"]),
            {**_snap_dimension(dims["order_year"], model_id, "order_year", source_column_id=None),
             "user_defined_attribute_id": str(attribute_id)},
            {**_snap_dimension(dims["broken"], model_id, "broken", source_column_id=None),
             "user_defined_attribute_id": str(attribute_id), "is_invalid": True},
        ],
        columns=[
            _snap_column(columns["amount"], fact, "amount"),
            _snap_column(columns["region"], fact, "region"),
            _snap_column(columns["channel"], fact, "channel"),
            {**_snap_column(columns["internal"], fact, "internal"), "is_hidden": "internal" in hidden},
            _snap_column(columns["city"], other, "city"),
            _snap_column(columns["line_note"], lines, "line_note"),
            _snap_column(columns["store"], stores, "store"),
            _snap_column(columns["orphan"], orphans, "orphan"),
        ],
        tables=[
            _snap_table(fact, "payments"), _snap_table(other, "cities"),
            _snap_table(lines, "lines"), _snap_table(stores, "stores"),
            _snap_table(orphans, "orphans"),
        ],
        joins=[
            _snap_join(_uuid(), fact, other, "many_to_one"),
            # Declared from the lines' side: many lines to one payment.
            _snap_join(_uuid(), lines, fact, line_cardinality),
            _snap_join(_uuid(), fact, stores, "left"),
        ],
    )
    if ambiguous_city:
        snap["joins"].append(_snap_join(_uuid(), fact, other, "many_to_one"))
    if region_alias is not None:
        # A second dimension over the region column, declared first or last.
        alias = _snap_dimension(_uuid(), model_id, "sales_region", source_column_id=columns["region"])
        snap["dimensions"].insert(0 if region_alias == "first" else len(snap["dimensions"]), alias)
    snap["user_defined_attributes"] = [{"id": str(attribute_id), "table_id": str(fact)}]
    snap["model"]["default_drill_dimension_ids"] = [str(dims[n]) for n in (default_ids or [])]
    snap["drill_through_sets"] = [
        {"id": str(_uuid()), "measure_id": str(measure_id), **entry}
        for entry in (drill_sets(columns, dims) if drill_sets else [])
    ]
    model = _model_with_version(slug="modely", deployed_version_id=version_id)
    model.id = model_id
    live = _measure(model_id=model_id, name="amount", source_column_id=columns["amount"])
    live.id = measure_id

    def make_db():
        return _make_snapshot_db(get_map={
            ("Measure", measure_id): live,
            ("Model", model_id): model,
            ("ModelVersion", version_id): _model_version(version_id, model_id, snap),
        })

    return make_db, measure_id


async def _detail_columns(make_db, measure_id, **kwargs) -> list[str]:
    sql, *_ = await build_drill_sql(
        measure_id=measure_id, hierarchy_id=None,
        grouping_levels=kwargs.pop("grouping_levels", []),
        cursor=None, limit=None, db=make_db(), **kwargs,
    )
    import sqlglot

    inner = sqlglot.parse_one(sql, read="postgres")
    select = inner.find(sqlglot.exp.Select)
    while select.args.get("from_") is not None and select.args["from_"].find(sqlglot.exp.Select):
        select = select.args["from_"].find(sqlglot.exp.Select)
    return [projection.alias_or_name for projection in select.expressions]


async def test_detail_columns_are_the_measures_own_set_when_it_has_one():
    make_db, measure_id = _detail_columns_fixture(
        drill_sets=lambda columns, dims: [{
            "detail_columns": [str(columns["channel"])],
            "joined_dimension_ids": [str(dims["city"])],
        }],
        default_ids=["region"],
    )
    assert await _detail_columns(make_db, measure_id) == ["channel", "city", "amount"]


async def test_detail_columns_are_the_models_default_set_without_an_own_set():
    make_db, measure_id = _detail_columns_fixture(default_ids=["city", "region"])
    # The modeller's order is kept; nothing else is added.
    assert await _detail_columns(make_db, measure_id) == ["city", "region", "amount"]


async def test_coordinates_that_differ_between_selected_cells_are_read_from_each_row():
    """Bug-11559 / Bug-11560: a drill on several cells shows, in every row,
    the coordinates that tell the cells apart, even beside a curated set."""
    make_db, measure_id = _detail_columns_fixture(default_ids=["city"])
    alternatives = [
        [{"column": "region", "value": "EU"}, {"column": "channel", "value": "Web"}],
        [{"column": "region", "value": "US"}, {"column": "channel", "value": "POS"}],
    ]
    assert await _detail_columns(make_db, measure_id, grouping_alternatives=alternatives) == [
        "region", "channel", "city", "amount",
    ]
    # One cell: its coordinates are one value each and stay out of the rows.
    assert await _detail_columns(
        make_db, measure_id, grouping_levels=[{"column": "region", "value": "EU"}],
    ) == ["city", "amount"]


@pytest.mark.parametrize("configured_source", ["default", "joined"])
@pytest.mark.parametrize("dimension", ["line_note", "store", "orphan"])
async def test_configured_drill_columns_refuse_unproven_value_rows(configured_source, dimension):
    """Bug-11187: curated child, unknown and disconnected paths must refuse."""
    options = (
        {"default_ids": [dimension]} if configured_source == "default"
        else {"drill_sets": lambda columns, dims: [{
            "detail_columns": [str(columns["region"])],
            "joined_dimension_ids": [str(dims[dimension])],
        }]}
    )
    make_db, measure_id = _detail_columns_fixture(**options)
    with pytest.raises(DrillSemanticError) as refused:
        await _detail_columns(make_db, measure_id)
    assert refused.value.error_code == "DRILL_DIMENSION_MULTIPLIES_MEASURE"


@pytest.mark.parametrize("configured_source", ["default", "joined"])
async def test_configured_drill_columns_refuse_ambiguous_paths(configured_source):
    """Bug-11187: two usable paths cannot prove one detail row per value."""
    options = (
        {"default_ids": ["city"]} if configured_source == "default"
        else {"drill_sets": lambda columns, dims: [{
            "joined_dimension_ids": [str(dims["city"])],
        }]}
    )
    make_db, measure_id = _detail_columns_fixture(ambiguous_city=True, **options)
    with pytest.raises(DrillSemanticError) as refused:
        await _detail_columns(make_db, measure_id)
    assert refused.value.error_code == "DRILL_DIMENSION_MULTIPLIES_MEASURE"


async def test_configured_drill_columns_refuse_many_to_many_paths():
    """Bug-11187: a configured many-to-many path is never row preserving."""
    make_db, measure_id = _detail_columns_fixture(default_ids=["line_note"],
                                                line_cardinality="many_to_many")
    with pytest.raises(DrillSemanticError) as refused:
        await _detail_columns(make_db, measure_id)
    assert refused.value.error_code == "DRILL_DIMENSION_MULTIPLIES_MEASURE"


async def test_configured_drill_columns_keep_same_table_attributes_and_safe_reversed_joins():
    """Bug-11187: table identity comes from metadata, including attributes."""
    make_db, measure_id = _detail_columns_fixture(default_ids=["region", "order_year", "line_note"],
                                                line_cardinality="one_to_many")
    assert await _detail_columns(make_db, measure_id) == ["region", "order_year", "line_note", "amount"]


@pytest.mark.parametrize("cardinality", [None, "one_to_many", "many_to_many"])
def test_selected_drill_tree_proves_filter_and_intermediate_rows(cardinality):
    """Bug-11194: an unprojected multiplying edge still repeats the value."""
    from types import SimpleNamespace
    from src.drill.semantic_builder import validate_drill_join_tree

    fact, dimension, filter_table, value_column = (_uuid() for _ in range(4))
    measure = SimpleNamespace(source_column_id=value_column)
    columns = {value_column: SimpleNamespace(model_table_id=fact)}
    safe = SimpleNamespace(left_table_id=fact, right_table_id=dimension,
                           cardinality="many_to_one", join_type="left")
    extra = SimpleNamespace(left_table_id=dimension, right_table_id=filter_table,
                            cardinality=cardinality, join_type="left")
    validate_drill_join_tree([measure], columns, {}, fact, [safe])
    with pytest.raises(DrillSemanticError) as refused:
        validate_drill_join_tree([measure], columns, {}, fact, [safe, extra])
    assert refused.value.error_code == "DRILL_DIMENSION_MULTIPLIES_MEASURE"


def test_selected_drill_tree_cannot_substitute_an_unknown_value_owner():
    """Bug-11194: an anchor is not proof of an unresolved measure's rows."""
    from types import SimpleNamespace
    from src.drill.semantic_builder import validate_drill_join_tree

    with pytest.raises(DrillSemanticError) as refused:
        validate_drill_join_tree([SimpleNamespace(source_column_id=_uuid())], {}, {}, _uuid(), [])
    assert refused.value.error_code == "DRILL_DIMENSION_MULTIPLIES_MEASURE"


async def test_hidden_unsafe_default_does_not_refuse_a_personas_safe_detail_columns():
    """Bug-11187: the proof applies only to the existing admitted surface."""
    make_db, measure_id = _detail_columns_fixture(default_ids=["region", "line_note"])
    assert await _detail_columns(make_db, measure_id,
                                 visible_dimension_names=frozenset({"region"})) == ["region", "amount"]


@pytest.mark.parametrize("declared", ["first", "last"])
async def test_a_detail_column_is_listed_by_the_dimension_the_persona_has(declared):
    """Bug-7283: two dimensions over one detail column; the caller's persona
    has one of them. The column is listed under that one whatever the
    declaration order."""
    make_db, measure_id = _detail_columns_fixture(
        drill_sets=lambda columns, dims: [{"detail_columns": [str(columns["region"])]}],
        region_alias=declared,
    )
    for visible in ("region", "sales_region"):
        assert await _detail_columns(
            make_db, measure_id, visible_dimension_names=frozenset({visible}),
        ) == [visible, "amount"]


async def test_a_set_that_names_no_column_does_not_define_the_columns():
    make_db, measure_id = _detail_columns_fixture(
        drill_sets=lambda columns, dims: [{"row_limit_override": 50}],
        default_ids=["city"],
    )
    assert await _detail_columns(make_db, measure_id) == ["city", "amount"]


async def test_without_any_set_the_columns_are_the_model_attributes_that_keep_the_rows():
    """Every attribute of the model that can be listed beside a row of the
    measure's table, by name: the attributes of that table and of a table it
    looks up (``city``). Not an attribute whose join repeats the measure's
    rows (``line_note``) or has no declared cardinality (``store``), not one
    with no join path (``orphan``), not an invalid dimension, and not a field
    on a column the modeller hid."""
    make_db, measure_id = _detail_columns_fixture(hidden=("internal",))
    assert await _detail_columns(make_db, measure_id) == [
        "channel", "city", "order_year", "region", "amount",
    ]
    make_db, measure_id = _detail_columns_fixture()
    assert await _detail_columns(make_db, measure_id) == [
        "channel", "city", "internal", "order_year", "region", "amount",
    ]


async def test_a_persona_that_sees_none_of_the_detail_columns_is_told_so():
    """The columns come from the persona's own model. When none of them is in
    it there is nothing to list, and the caller gets a message that names no
    column."""
    make_db, measure_id = _detail_columns_fixture(default_ids=["city", "region"])
    with pytest.raises(DrillSemanticError) as refused:
        await _detail_columns(
            make_db, measure_id, visible_dimension_names=frozenset({"channel"}),
        )
    assert refused.value.error_code == "DRILL_NO_COLUMN_AVAILABLE"
    assert "city" not in str(refused.value) and "region" not in str(refused.value)


async def test_a_time_comparison_has_no_detail_rows_and_says_where_they_are():
    """A time comparison is calculated from the periods of its base measure;
    no fact row holds its value. Asking for its detail rows is answered with a
    message that names the base measure, not with a statement the source
    refuses."""
    model_id, version_id, base_id, variant_id, column_id = (_uuid() for _ in range(5))
    snap_json = _snapshot(
        model_id=model_id,
        measures=[
            _snap_measure(base_id, model_id, "amount", source_column_id=column_id),
            {**_snap_measure(variant_id, model_id, "amount_prior_year",
                             source_column_id=column_id),
             "variant_kind": "prior_year", "variant_of_measure_id": str(base_id)},
        ],
        dimensions=[_snap_dimension(_uuid(), model_id, "region", source_column_id=_uuid())],
    )
    model = _model_with_version(slug="modely", deployed_version_id=version_id)
    model.id = model_id
    live = _measure(model_id=model_id, name="amount_prior_year")
    live.id = variant_id
    db = _make_snapshot_db(get_map={
        ("Measure", variant_id): live,
        ("Model", model_id): model,
        ("ModelVersion", version_id): _model_version(version_id, model_id, snap_json),
    })
    with pytest.raises(DrillSemanticError) as refused:
        await build_drill_sql(
            measure_id=variant_id, hierarchy_id=None, grouping_levels=[],
            cursor=None, limit=None, db=db, detail_rows=True,
        )
    assert refused.value.error_code == "DRILL_TIME_COMPARISON_HAS_NO_ROWS"
    assert "'amount_prior_year' is a time comparison" in str(refused.value)
    assert "detail rows of 'amount'" in str(refused.value)


@pytest.mark.parametrize("same_model", [False, True])
async def test_live_time_comparison_names_only_its_own_base_measure(same_model):
    """Bug-13426 / Bug-8989: a stored base id cannot disclose a foreign measure name."""
    from shared.db.models import Measure

    model_id, base_id = _uuid(), _uuid()
    variant = _measure(model_id=model_id, name="amount_prior_year")
    variant.variant_kind = "prior_year"
    variant.variant_of_measure_id = base_id
    base = _measure(model_id=model_id if same_model else _uuid(), name="private_amount")
    base.id = base_id
    model = _model()
    model.id = model_id
    db = _make_db(get_map={
        ("Measure", variant.id): variant,
        ("Measure", base_id): base,
        ("Model", model_id): model,
    })

    async def execute(statement):
        if statement.column_descriptions[0].get("entity") is Measure:
            return FakeResult([base] if same_model else [])
        return FakeResult([])

    db.execute = AsyncMock(side_effect=execute)
    with pytest.raises(DrillSemanticError) as refused:
        await build_drill_sql(
            measure_id=variant.id, hierarchy_id=None, grouping_levels=[],
            cursor=None, limit=None, db=db, detail_rows=True,
        )
    assert refused.value.error_code == "DRILL_TIME_COMPARISON_HAS_NO_ROWS"
    assert ("private_amount" in str(refused.value)) is same_model


async def test_detail_columns_are_taken_from_the_personas_own_model():
    """A column outside the persona's model is not part of the answer; the
    cell's own coordinate stays (the query that names it is bound over the
    persona's model like any other)."""
    make_db, measure_id = _detail_columns_fixture(default_ids=["city", "region", "channel"])
    assert await _detail_columns(
        make_db, measure_id, visible_dimension_names=frozenset({"region", "channel"}),
    ) == ["region", "channel", "amount"]
    make_db, measure_id = _detail_columns_fixture()
    assert await _detail_columns(
        make_db, measure_id, visible_dimension_names=frozenset({"region"}),
        grouping_levels=[{"column": "channel", "value": "web"}],
    ) == ["channel", "region", "amount"]


async def test_detail_rows_never_step_a_hierarchy_down():
    """An OLAP client's DRILLTHROUGH asks for the rows behind the cell. With
    ``detail_rows`` a drillable hierarchy is not stepped down, and none is
    chosen."""
    model_id, version_id, measure_id = _uuid(), _uuid(), _uuid()
    table, amount_col, year_col, month_col, hierarchy = (_uuid() for _ in range(5))
    snap = _snapshot(
        model_id=model_id,
        measures=[_snap_measure(measure_id, model_id, "amount", source_column_id=amount_col)],
        dimensions=[
            _snap_dimension(_uuid(), model_id, "year", source_column_id=year_col),
            _snap_dimension(_uuid(), model_id, "month", source_column_id=month_col),
        ],
        columns=[
            _snap_column(amount_col, table, "amount"),
            _snap_column(year_col, table, "year"),
            _snap_column(month_col, table, "month"),
        ],
        tables=[_snap_table(table, "payments")],
    )
    snap["hierarchies"] = [{
        "id": str(hierarchy), "name": "Calendar", "levels": [
            {"ordinal": 0, "name": "Year", "key_attribute_id": str(year_col),
             "key_attribute_source": "physical_column"},
            {"ordinal": 1, "name": "Month", "key_attribute_id": str(month_col),
             "key_attribute_source": "physical_column"},
        ],
    }]
    model = _model_with_version(slug="modely", deployed_version_id=version_id)
    model.id = model_id
    live = _measure(model_id=model_id, name="amount", source_column_id=amount_col)
    live.id = measure_id

    def make_db():
        return _make_snapshot_db(get_map={
            ("Measure", measure_id): live, ("Model", model_id): model,
            ("ModelVersion", version_id): _model_version(version_id, model_id, snap),
        })

    cell = [{"column": "year", "value": 2025}]
    _sql, _m, _spec, _limit, drill_dim, mode, *_ = await build_drill_sql(
        measure_id=measure_id, hierarchy_id=None, grouping_levels=cell,
        cursor=None, limit=None, db=make_db(),
    )
    assert mode == "hierarchy" and drill_dim.name == "month"  # the web drill-down

    sql, _m, _spec, _limit, drill_dim, mode, *_ = await build_drill_sql(
        measure_id=measure_id, hierarchy_id=None, grouping_levels=cell,
        cursor=None, limit=None, db=make_db(), detail_rows=True,
    )
    assert mode == "leaf" and drill_dim is None
    assert "GROUP BY" not in sql


@pytest.mark.parametrize("connector", ["postgresql", "sqlserver"])
async def test_drill_projection_carries_declared_types_without_sampling_rows(connector):
    from shared.db.models import Measure, Model, ModelVersion

    make_db, measure_id = _detail_columns_fixture()
    db = make_db()
    measure = await db.get(Measure, measure_id)
    model = await db.get(Model, measure.model_id)
    version = await db.get(ModelVersion, model.deployed_version_id)
    declarations = {"amount": "numeric(38,18)", "region": "text", "channel": "boolean"}
    if connector == "sqlserver":
        declarations["channel"] = "timestamp"
    connection_id, source_id = _uuid(), _uuid()
    version.snapshot_json["data_sources"] = [{
        "id": str(source_id), "source_type": "jdbc", "project_connection_id": str(connection_id),
    }]
    version.snapshot_json["tables"][0]["source_id"] = str(source_id)
    db.execute.return_value = FakeResult([(connection_id, connector)])
    for column in version.snapshot_json["columns"]:
        column["data_type"] = declarations.get(column["column_name"], "text")
    version.snapshot_json["user_defined_attributes"][0]["output_data_type"] = "integer"
    projection = DrillProjection()
    await build_drill_sql(
        measure_id=measure_id, hierarchy_id=None, grouping_levels=[
            {"column": "region", "value": "00123"},
        ], db=db, detail_rows=True,
        visible_dimension_names=frozenset({"region", "channel", "order_year"}),
        projection=projection,
    )
    assert projection.column_types == {
        **declarations, "order_year": "integer",
        "channel": "bytea" if connector == "sqlserver" else "boolean",
    }
    assert projection.measure_column == "amount"


@pytest.mark.parametrize(
    "agg,input_type,expected_type",
    [
        ("min", "date", "date"),
        ("max", "date", "date"),
        ("min", "text", "text"),
        ("max", "text", "text"),
        ("count", "text", "bigint"),
        ("sum", "integer", "numeric"),
    ],
)
async def test_step_down_drill_preserves_min_max_input_type(agg, input_type, expected_type):
    """Bug-11449: MIN/MAX step-down keeps the input field type (e.g. date/text);
    aggregations that change the output type (COUNT -> bigint, SUM -> numeric) use the aggregate output type."""
    model_id, version_id, measure_id = _uuid(), _uuid(), _uuid()
    table, amount_col, year_col, month_col, hierarchy = (_uuid() for _ in range(5))
    snap = _snapshot(
        model_id=model_id,
        measures=[_snap_measure(
            measure_id, model_id, "m_val",
            source_column_id=amount_col, default_agg=agg,
        )],
        dimensions=[
            _snap_dimension(_uuid(), model_id, "year", source_column_id=year_col),
            _snap_dimension(_uuid(), model_id, "month", source_column_id=month_col),
        ],
        columns=[
            {**_snap_column(amount_col, table, "val"), "data_type": input_type},
            _snap_column(year_col, table, "year"),
            _snap_column(month_col, table, "month"),
        ],
        tables=[_snap_table(table, "payments")],
    )
    snap["hierarchies"] = [{
        "id": str(hierarchy), "name": "Calendar", "levels": [
            {"ordinal": 0, "name": "Year", "key_attribute_id": str(year_col),
             "key_attribute_source": "physical_column"},
            {"ordinal": 1, "name": "Month", "key_attribute_id": str(month_col),
             "key_attribute_source": "physical_column"},
        ],
    }]
    model = _model_with_version(slug="modely", deployed_version_id=version_id)
    model.id = model_id
    live = _measure(
        model_id=model_id, name="m_val", default_agg=agg,
        source_column_id=amount_col,
    )
    live.id = measure_id
    db = _make_snapshot_db(get_map={
        ("Measure", measure_id): live,
        ("Model", model_id): model,
        ("ModelVersion", version_id): _model_version(version_id, model_id, snap),
    })
    projection = DrillProjection()
    await build_drill_sql(
        measure_id=measure_id, hierarchy_id=None,
        grouping_levels=[{"column": "year", "value": 2025}],
        cursor=None, limit=None, db=db, projection=projection,
    )
    assert projection.column_types["m_val"] == expected_type
    assert projection.measure_column == "m_val"


def test_a_wide_detail_projection_keeps_a_bounded_order_key_with_its_unique_tail():
    """Bug-11005: the fallback lists every attribute that goes with the
    measure. Above the bound on order terms the drill-through failed with a
    500; the key now keeps the leading columns that fit and always the
    PK-backed tail, so the order stays total and a cursor can be minted."""
    from src.drill.cursor import MAX_ORDER_TERMS, CursorOrderTerm, DrillCursorSpec
    from src.drill.semantic_builder import bounded_order_columns

    wide = [f"attribute_{i}" for i in range(MAX_ORDER_TERMS + 40)] + ["payment_id"]
    key = bounded_order_columns(wide, ("payment_id",))
    assert len(key) == MAX_ORDER_TERMS
    assert key[-1] == "payment_id" and key[:3] == wide[:3]
    DrillCursorSpec.build(
        scope={"model_id": "m"}, order_terms=[CursorOrderTerm(c) for c in key], stable=True,
    )
    # A key that fits is not touched; without a unique tail the head is cut.
    assert bounded_order_columns(wide[:5], ("payment_id",)) == wide[:5]
    assert bounded_order_columns(wide[:-1], ()) == wide[:MAX_ORDER_TERMS]
